# foamQueue

OpenFOAM-aware `squeue --me` for Slurm clusters. It finds your running
OpenFOAM jobs, detects each case directory, and prints simulation progress from
`system/controlDict` and the latest solver log time. It also shows CPU cores
from `system/decomposeParDict` `numberOfSubdomains`.

## Install

Clone this repository on a shared cluster and install it:

```bash
git clone https://github.com/cloner0110/foamQueue.git
cd foamQueue
python3 -m pip install --user --no-build-isolation .
export PATH="$HOME/.local/bin:$PATH"
```

Check it installed:

```bash
foamQueue --version
```

If you install a newer copy over an old one:

```bash
python3 -m pip install --user --no-build-isolation --force-reinstall .
hash -r
```

After PyPI publishing, users can install with:

```bash
pipx install foamqueue
```

or:

```bash
python3 -m pip install --user foamqueue
```

## Usage

Show all current user's OpenFOAM jobs:

```bash
foamQueue --me
```

Show one case directory:

```bash
foamQueue /path/to/case
```

Show the current directory:

```bash
foamQueue
```

JSON output:

```bash
foamQueue --me --json
```

Example:

```text
$ foamQueue --me
JOBID      CORES STATE      CASE                                     PROGRESS                   PCT           TIME NAME
3310          24 RUNNING    mimic3-H070T25/flexibleStem-Smaller      [#################---]   85.0%     33.9881/40 flexStem_1
3311          24 RUNNING    mimic3-H070T25/flexibleStem-Larger       [######--------------]   30.0%          12/40 flexStem_2
3298           ? PENDING    ?                                        [????????????????????]       ?              ? cavity_base
```

## What It Reads

- `squeue --me` for the user's Slurm jobs
- `scontrol show job -o <jobid>` for job script and working directory
- Slurm scripts for `cd /case/path`, `#SBATCH --chdir`, and OpenFOAM `-case`
- `system/controlDict` for `startTime` and `endTime`
- `system/decomposeParDict` for `numberOfSubdomains`
- `log.*` files, then numeric time directories, for current simulation time

## Development

Run from source without installing:

```bash
PYTHONPATH=src python3 -m foam_queue --me
```

Run tests:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

## License

MIT — see [LICENSE](LICENSE).
