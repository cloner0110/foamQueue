import tempfile
import unittest
from pathlib import Path

from foam_queue.cli import SlurmJob, case_progress, job_case_progress, parse_scontrol, strip_openfoam_comments


class ProgressTests(unittest.TestCase):
    def make_case(self, root: Path, control: str, log: str | None = None, cores: int | None = None) -> Path:
        case = root / "case"
        (case / "system").mkdir(parents=True)
        (case / "system" / "controlDict").write_text(control, encoding="utf-8")
        if cores is not None:
            (case / "system" / "decomposeParDict").write_text(
                f"numberOfSubdomains {cores};\nmethod scotch;\n",
                encoding="utf-8",
            )
        if log is not None:
            (case / "log.pimpleFoam").write_text(log, encoding="utf-8")
        return case

    def test_case_progress_from_log_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self.make_case(
                Path(tmp),
                """
                startTime 0;
                endTime 4;
                """,
                """
                Time = 0.5
                Solving...
                Time = 1.0
                """,
                cores=12,
            )

            progress = case_progress(case)

            self.assertEqual(progress.cpu_cores, 12)
            self.assertEqual(progress.current_time, 1.0)
            self.assertEqual(progress.end_time, 4.0)
            self.assertEqual(progress.percent, 25.0)
            self.assertEqual(progress.current_source, "log.pimpleFoam")

    def test_case_progress_from_time_directory_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            case = self.make_case(
                Path(tmp),
                """
                startTime 1;
                endTime 5;
                """,
            )
            (case / "3.5").mkdir()

            progress = case_progress(case)

            self.assertEqual(progress.current_time, 3.5)
            self.assertEqual(progress.percent, 62.5)

    def test_strip_openfoam_comments(self):
        text = strip_openfoam_comments(
            """
            startTime 0; // ignored
            /* endTime 10; */
            endTime 4;
            """
        )

        self.assertIn("startTime 0;", text)
        self.assertNotIn("endTime 10", text)
        self.assertIn("endTime 4;", text)

    def test_parse_scontrol_fields_with_paths(self):
        fields = parse_scontrol(
            "JobId=123 JobName=cavity JobState=RUNNING WorkDir=/scratch/me/case "
            "Command=/scratch/me/case/Allrun StdOut=/scratch/me/case/slurm-123.out"
        )

        self.assertEqual(fields["JobId"], "123")
        self.assertEqual(fields["WorkDir"], "/scratch/me/case")
        self.assertEqual(fields["Command"], "/scratch/me/case/Allrun")

    def test_job_case_progress_follows_cd_in_slurm_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            case = self.make_case(
                root,
                """
                startTime 0;
                endTime 10;
                """,
                "Time = 4\n",
                cores=24,
            )
            script = scripts / "run.slurm"
            script.write_text(
                f"""
                #!/bin/bash
                #SBATCH --job-name=cavity
                cd $SLURM_SUBMIT_DIR
                source /usr/lib/openfoam/openfoam2312/etc/bashrc
                cd {case} && ./Allrun
                """,
                encoding="utf-8",
            )
            job = SlurmJob(
                job_id="123",
                name="cavity",
                state="RUNNING",
                elapsed="1:23",
                time_left="4:56",
                reason="node",
                work_dir=str(scripts),
                command=str(script),
            )

            progress = job_case_progress(job).progress

            self.assertIsNotNone(progress)
            self.assertEqual(progress.case_dir, str(case.resolve()))
            self.assertEqual(progress.cpu_cores, 24)
            self.assertEqual(progress.current_time, 4.0)
            self.assertEqual(progress.percent, 40.0)

    def test_job_case_progress_follows_case_argument_in_slurm_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            case = self.make_case(
                root,
                """
                startTime 0;
                endTime 5;
                """,
                "Time = 2\n",
            )
            script = scripts / "run.slurm"
            script.write_text(
                f"""
                #!/bin/bash
                CASE_DIR={case}
                interFoam -case "$CASE_DIR"
                """,
                encoding="utf-8",
            )
            job = SlurmJob(
                job_id="124",
                name="cavity",
                state="RUNNING",
                elapsed="1:23",
                time_left="4:56",
                reason="node",
                work_dir=str(scripts),
                command=str(script),
            )

            progress = job_case_progress(job).progress

            self.assertIsNotNone(progress)
            self.assertEqual(progress.case_dir, str(case.resolve()))
            self.assertEqual(progress.current_time, 2.0)
            self.assertEqual(progress.percent, 40.0)


if __name__ == "__main__":
    unittest.main()
