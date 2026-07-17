from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Sequence

from . import __version__


CONTROL_DICT = Path("system") / "controlDict"
DECOMPOSE_PAR_DICT = Path("system") / "decomposeParDict"
TIME_RE = re.compile(r"^\s*Time\s*=\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*$", re.MULTILINE)
NUMERIC_NAME_RE = re.compile(r"^[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?$")
SLURM_FIELD_RE = re.compile(r"(?:^| )([A-Za-z][A-Za-z0-9_]*?)=(.*?)(?= [A-Za-z][A-Za-z0-9_]*=|$)")
SHELL_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
SHELL_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


@dataclass(frozen=True)
class CaseProgress:
    case_dir: str
    cpu_cores: int | None
    current_time: float | None
    start_time: float | None
    end_time: float | None
    percent: float | None
    current_source: str | None
    status: str
    message: str | None = None


@dataclass(frozen=True)
class SlurmJob:
    job_id: str
    name: str
    state: str
    elapsed: str
    time_left: str
    reason: str
    work_dir: str | None = None
    command: str | None = None
    stdout: str | None = None
    stderr: str | None = None


@dataclass(frozen=True)
class JobProgress:
    job: SlurmJob
    progress: CaseProgress | None


def strip_openfoam_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//.*$", "", text, flags=re.MULTILINE)


def read_foam_dict_value(path: Path, key: str) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    cleaned = strip_openfoam_comments(text)
    match = re.search(rf"^\s*{re.escape(key)}\s+([^;]+);", cleaned, flags=re.MULTILINE)
    if not match:
        return None
    return match.group(1).strip()


def read_control_value(case_dir: Path, key: str) -> str | None:
    return read_foam_dict_value(case_dir / CONTROL_DICT, key)


def parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", value)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.search(r"[-+]?\d+", value)
    if not match:
        return None
    try:
        parsed = int(match.group(0))
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def decompose_cores(case_dir: Path) -> int | None:
    return parse_int(read_foam_dict_value(case_dir / DECOMPOSE_PAR_DICT, "numberOfSubdomains"))


def is_openfoam_case(path: Path) -> bool:
    return (path / CONTROL_DICT).is_file()


def find_case_root(path: Path) -> Path | None:
    path = path.expanduser()
    if path.is_file():
        path = path.parent
    try:
        path = path.resolve()
    except OSError:
        path = path.absolute()

    for candidate in (path, *path.parents):
        if is_openfoam_case(candidate):
            return candidate
    return None


def numeric_time_dirs(path: Path) -> list[tuple[float, Path]]:
    times: list[tuple[float, Path]] = []
    try:
        entries = list(path.iterdir())
    except OSError:
        return times

    for entry in entries:
        if entry.is_dir() and NUMERIC_NAME_RE.match(entry.name):
            try:
                times.append((float(entry.name), entry))
            except ValueError:
                continue
    return times


def latest_numeric_time(case_dir: Path) -> tuple[float, str] | None:
    times = numeric_time_dirs(case_dir)
    if not times:
        processor0 = case_dir / "processor0"
        times = numeric_time_dirs(processor0)
    if not times:
        return None

    value, path = max(times, key=lambda item: item[0])
    try:
        source = str(path.relative_to(case_dir))
    except ValueError:
        source = str(path)
    return value, source


def candidate_log_files(case_dir: Path) -> list[Path]:
    patterns = ("log", "log.*", "*.log")
    seen: set[Path] = set()
    logs: list[Path] = []
    for pattern in patterns:
        for path in case_dir.glob(pattern):
            if path in seen or not path.is_file():
                continue
            if path.suffix in {".gz", ".zip", ".bz2", ".xz"}:
                continue
            seen.add(path)
            logs.append(path)
    return sorted(logs, key=lambda item: item.stat().st_mtime if item.exists() else 0.0, reverse=True)


def read_tail(path: Path, max_bytes: int = 2_000_000) -> str:
    with path.open("rb") as handle:
        try:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
        except OSError:
            handle.seek(0)
        return handle.read().decode("utf-8", errors="replace")


def latest_log_time(case_dir: Path) -> tuple[float, str] | None:
    latest: tuple[float, str, float] | None = None
    for path in candidate_log_files(case_dir):
        try:
            text = read_tail(path)
        except OSError:
            continue
        matches = TIME_RE.findall(text)
        if not matches:
            continue
        try:
            value = float(matches[-1])
        except ValueError:
            continue
        mtime = path.stat().st_mtime
        if latest is None or mtime > latest[2]:
            latest = (value, path.name, mtime)

    if latest is None:
        return None
    return latest[0], latest[1]


def compute_percent(current: float | None, start: float | None, end: float | None) -> float | None:
    if current is None or end is None:
        return None
    start = 0.0 if start is None else start
    span = end - start
    if span <= 0:
        return None
    percent = ((current - start) / span) * 100.0
    if math.isnan(percent) or math.isinf(percent):
        return None
    return max(0.0, min(100.0, percent))


def case_progress(path: Path) -> CaseProgress:
    case_root = find_case_root(path)
    if case_root is None:
        return CaseProgress(
            case_dir=str(path.expanduser()),
            cpu_cores=None,
            current_time=None,
            start_time=None,
            end_time=None,
            percent=None,
            current_source=None,
            status="not-openfoam",
            message="no system/controlDict found",
        )

    start_time = parse_float(read_control_value(case_root, "startTime"))
    end_time = parse_float(read_control_value(case_root, "endTime"))
    cpu_cores = decompose_cores(case_root)
    current = latest_log_time(case_root) or latest_numeric_time(case_root)
    current_time = current[0] if current else start_time
    current_source = current[1] if current else "startTime"
    percent = compute_percent(current_time, start_time, end_time)

    if end_time is None:
        status = "unknown"
        message = "endTime not found in system/controlDict"
    elif current_time is None:
        status = "unknown"
        message = "no log Time entries or numeric time directories found"
    elif percent is not None and percent >= 100.0:
        status = "complete"
        message = None
    else:
        status = "running-or-incomplete"
        message = None

    return CaseProgress(
        case_dir=str(case_root),
        cpu_cores=cpu_cores,
        current_time=current_time,
        start_time=start_time,
        end_time=end_time,
        percent=percent,
        current_source=current_source,
        status=status,
        message=message,
    )


def run_command(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def slurm_available() -> bool:
    return shutil.which("squeue") is not None


def squeue_me() -> list[SlurmJob]:
    if not slurm_available():
        raise RuntimeError("squeue was not found on PATH")

    base_args = ["squeue", "--me", "--noheader", "--format=%A|%j|%T|%M|%L|%R"]
    result = run_command(base_args)
    if result.returncode != 0:
        fallback = ["squeue", "-u", getpass.getuser(), "--noheader", "--format=%A|%j|%T|%M|%L|%R"]
        result = run_command(fallback)

    if result.returncode != 0:
        stderr = result.stderr.strip() or "unknown squeue error"
        raise RuntimeError(stderr)

    jobs: list[SlurmJob] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.rstrip("\n").split("|", 5)
        parts += [""] * (6 - len(parts))
        jobs.append(
            SlurmJob(
                job_id=parts[0].strip(),
                name=parts[1].strip(),
                state=parts[2].strip(),
                elapsed=parts[3].strip(),
                time_left=parts[4].strip(),
                reason=parts[5].strip(),
            )
        )
    return [enrich_job_with_scontrol(job) for job in jobs]


def parse_scontrol(output: str) -> dict[str, str]:
    return {match.group(1): match.group(2).strip() for match in SLURM_FIELD_RE.finditer(output.strip())}


def enrich_job_with_scontrol(job: SlurmJob) -> SlurmJob:
    if shutil.which("scontrol") is None:
        return job

    result = run_command(["scontrol", "show", "job", "-o", job.job_id])
    if result.returncode != 0:
        return job

    fields = parse_scontrol(result.stdout)
    return SlurmJob(
        job_id=job.job_id,
        name=job.name,
        state=job.state or fields.get("JobState", ""),
        elapsed=job.elapsed,
        time_left=job.time_left,
        reason=job.reason,
        work_dir=clean_slurm_path(fields.get("WorkDir")),
        command=clean_slurm_path(fields.get("Command")),
        stdout=clean_slurm_path(fields.get("StdOut")),
        stderr=clean_slurm_path(fields.get("StdErr")),
    )


def clean_slurm_path(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value in {"", "(null)", "None", "N/A"}:
        return None
    return value


def possible_job_paths(job: SlurmJob) -> Iterable[Path]:
    seen: set[Path] = set()

    def emit(path: Path) -> Iterable[Path]:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            resolved = path.expanduser().absolute()
        if resolved in seen:
            return
        seen.add(resolved)
        yield path

    for value in (job.work_dir, job.command, job.stdout, job.stderr):
        if not value:
            continue
        path = resolve_job_path(value, job)
        if path.name in {"slurm-%j.out", "slurm-%A.out", "slurm-%A_%a.out"}:
            continue
        candidate = path if path.is_dir() else path.parent
        yield from emit(candidate)

    for path in paths_from_slurm_script(job):
        yield from emit(path)


def resolve_job_path(
    value: str,
    job: SlurmJob,
    variables: dict[str, str] | None = None,
    base_dir: Path | None = None,
) -> Path:
    expanded = expand_job_vars(value, job, variables or {})
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        if base_dir is not None:
            path = base_dir / path
        elif job.work_dir:
            path = Path(job.work_dir).expanduser() / path
    return path


def expand_job_vars(value: str, job: SlurmJob, variables: dict[str, str]) -> str:
    defaults = {
        "HOME": str(Path.home()),
        "PWD": job.work_dir or "",
        "SLURM_SUBMIT_DIR": job.work_dir or "",
        "SLURM_JOB_ID": job.job_id,
        "SLURM_JOB_NAME": job.name,
    }

    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name in variables:
            return variables[name]
        if name in defaults:
            return defaults[name]
        return os.environ.get(name, match.group(0))

    expanded = value
    for _ in range(3):
        next_value = SHELL_VAR_RE.sub(replace, expanded)
        if next_value == expanded:
            break
        expanded = next_value
    return expanded


def paths_from_slurm_script(job: SlurmJob) -> list[Path]:
    if not job.command:
        return []

    script = resolve_job_path(job.command, job)
    if not script.is_file():
        return []

    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    variables: dict[str, str] = {}
    paths: list[Path] = []
    base_dir = Path(job.work_dir).expanduser() if job.work_dir else script.parent
    current_dir = base_dir

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        if stripped.startswith("#SBATCH"):
            paths.extend(paths_from_sbatch_directive(stripped, job, variables, current_dir))
            continue

        tokens = shell_tokens(stripped)
        if not tokens:
            continue

        i = 0
        while i < len(tokens):
            token = tokens[i]
            assignment = SHELL_ASSIGNMENT_RE.match(token)
            if assignment:
                name, raw_value = assignment.groups()
                variables[name] = expand_job_vars(raw_value, job, variables)
                i += 1
                continue

            if token == "cd" and i + 1 < len(tokens):
                current_dir = resolve_job_path(tokens[i + 1], job, variables, current_dir)
                paths.append(current_dir)
                i += 2
                continue

            if token == "-case" and i + 1 < len(tokens):
                paths.append(resolve_job_path(tokens[i + 1], job, variables, current_dir))
                i += 2
                continue
            if token.startswith("-case="):
                paths.append(resolve_job_path(token.split("=", 1)[1], job, variables, current_dir))
            i += 1

    return paths


def paths_from_sbatch_directive(
    line: str,
    job: SlurmJob,
    variables: dict[str, str],
    current_dir: Path,
) -> list[Path]:
    tokens = shell_tokens(line.removeprefix("#SBATCH").strip())
    paths: list[Path] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.startswith("--chdir="):
            paths.append(resolve_job_path(token.split("=", 1)[1], job, variables, current_dir))
        elif token in {"--chdir", "-D"} and i + 1 < len(tokens):
            paths.append(resolve_job_path(tokens[i + 1], job, variables, current_dir))
            i += 1
        i += 1
    return paths


def shell_tokens(line: str) -> list[str]:
    line = re.sub(r"(&&|\|\||;)", r" \1 ", line)
    try:
        return shlex.split(line, comments=True, posix=True)
    except ValueError:
        return []




def nearby_cases(root: Path, max_depth: int = 2) -> list[Path]:
    root = root.expanduser()
    if is_openfoam_case(root):
        return [root]
    if max_depth <= 0 or not root.is_dir():
        return []

    cases: list[Path] = []
    queue: list[tuple[Path, int]] = [(root, 0)]
    seen: set[Path] = set()
    while queue:
        path, depth = queue.pop(0)
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path.absolute()
        if resolved in seen:
            continue
        seen.add(resolved)

        if is_openfoam_case(path):
            cases.append(path)
            continue
        if depth >= max_depth:
            continue
        try:
            children = [child for child in path.iterdir() if child.is_dir() and not child.name.startswith(".")]
        except OSError:
            continue
        queue.extend((child, depth + 1) for child in children)
    return cases


def job_case_progress(job: SlurmJob) -> JobProgress:
    for path in possible_job_paths(job):
        root = find_case_root(path)
        if root is not None:
            return JobProgress(job=job, progress=case_progress(root))

        for case in nearby_cases(path):
            return JobProgress(job=job, progress=case_progress(case))

    return JobProgress(job=job, progress=None)


def progress_bar(percent: float | None, width: int) -> str:
    width = max(4, width)
    if percent is None:
        return "[" + "?" * width + "]"
    filled = round((percent / 100.0) * width)
    filled = max(0, min(width, filled))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def fmt_float(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value:g}"


def fmt_percent(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value:5.1f}%"


def progress_time_text(progress: CaseProgress) -> str:
    return f"{fmt_float(progress.current_time)}/{fmt_float(progress.end_time)}"


def fmt_cores(value: int | None) -> str:
    if value is None:
        return "?"
    return str(value)


def print_case_table(progresses: Sequence[CaseProgress], width: int) -> None:
    rows = []
    for progress in progresses:
        rows.append(
            (
                progress.case_dir,
                fmt_cores(progress.cpu_cores),
                progress_bar(progress.percent, width),
                fmt_percent(progress.percent),
                progress_time_text(progress),
                progress.status,
                progress.current_source or "?",
                progress.message or "",
            )
        )

    print("CASE".ljust(36), "CORES".rjust(5), "PROGRESS".ljust(width + 2), "PCT".rjust(7), "TIME".rjust(14), "STATUS", "SOURCE")
    for case_dir, cores, bar, pct, time_text, status, source, message in rows:
        case_display = format_case_path(case_dir, 36)
        extra = f"  {message}" if message else ""
        print(f"{case_display.ljust(36)} {cores.rjust(5)} {bar.ljust(width + 2)} {pct.rjust(7)} {time_text.rjust(14)} {status} {source}{extra}")


def print_job_table(job_progresses: Sequence[JobProgress], width: int) -> None:
    case_width = 40
    print("JOBID".ljust(10), "CORES".rjust(5), "STATE".ljust(10), "CASE".ljust(case_width), "PROGRESS".ljust(width + 2), "PCT".rjust(7), "TIME".rjust(14), "NAME")
    for item in job_progresses:
        job = item.job
        progress = item.progress
        if progress is None:
            print(f"{job.job_id.ljust(10)} {'?'.rjust(5)} {job.state.ljust(10)} {'?'.ljust(case_width)} {progress_bar(None, width).ljust(width + 2)} {'?'.rjust(7)} {'?'.rjust(14)} {job.name}")
            continue
        case_display = format_case_path(progress.case_dir, case_width)
        print(
            f"{job.job_id.ljust(10)} {fmt_cores(progress.cpu_cores).rjust(5)} {job.state.ljust(10)} {case_display.ljust(case_width)} "
            f"{progress_bar(progress.percent, width).ljust(width + 2)} {fmt_percent(progress.percent).rjust(7)} "
            f"{progress_time_text(progress).rjust(14)} {job.name}"
        )


def format_case_path(value: str, width: int) -> str:
    path = Path(value)
    compact = f"{path.parent.name}/{path.name}" if path.parent.name else path.name
    if compact and len(compact) <= width:
        return compact
    return truncate_middle(value, width)


def truncate_middle(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 5:
        return value[:width]
    left = max(1, (width - 3) // 2)
    right = max(1, width - 3 - left)
    return value[:left] + "..." + value[-right:]


def json_default(value: object) -> object:
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="foamQueue",
        description="Show OpenFOAM simulation progress for Slurm jobs or case directories.",
    )
    parser.add_argument("dirs", nargs="*", help="OpenFOAM case directories. Defaults to the current directory unless --me is used.")
    parser.add_argument("--me", action="store_true", help="List OpenFOAM jobs for the current Slurm user, similar to squeue --me.")
    parser.add_argument("--all-jobs", action="store_true", help="With --me, include Slurm jobs whose OpenFOAM case directory could not be detected.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of a table.")
    parser.add_argument("--bar-width", type=int, default=20, help="Progress bar width. Default: 20.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.me:
            jobs = squeue_me()
            items = [job_case_progress(job) for job in jobs]
            if not args.all_jobs:
                items = [item for item in items if item.progress is not None]
            if args.json:
                print(json.dumps(items, default=json_default, indent=2))
            else:
                print_job_table(items, args.bar_width)
            return 0

        dirs = args.dirs or ["."]
        progresses = [case_progress(Path(path)) for path in dirs]
        if args.json:
            print(json.dumps(progresses, default=json_default, indent=2))
        else:
            print_case_table(progresses, args.bar_width)

        return 1 if any(progress.status == "not-openfoam" for progress in progresses) else 0
    except RuntimeError as exc:
        print(f"foamQueue: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
