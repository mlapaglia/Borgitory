
# Borgitory
[![OpenSSF Baseline](https://www.bestpractices.dev/projects/12059/baseline)](https://www.bestpractices.dev/projects/12059)
[![codecov](https://codecov.io/gh/mlapaglia/Borgitory/graph/badge.svg?token=3XFFTWSKTB)](https://codecov.io/gh/mlapaglia/Borgitory)
[![build](https://img.shields.io/github/actions/workflow/status/mlapaglia/borgitory/build.yml?logo=github)](https://github.com/mlapaglia/Borgitory/actions/workflows/release.yml)
[![sponsors](https://img.shields.io/github/sponsors/mlapaglia?logo=githubsponsors)](https://github.com/sponsors/mlapaglia)
[![docker pulls](https://img.shields.io/docker/pulls/mlapaglia/borgitory?logo=docker&label=pulls)](https://hub.docker.com/r/mlapaglia/borgitory)
[![pypi downloads](https://img.shields.io/pypi/dm/borgitory?style=flat&logo=pypi&logoColor=%23ffd343&label=downloads&labelColor=%23ffd343&link=https%3A%2F%2Fpypi.org%2Fproject%2Fborgitory%2F)](https://pypi.org/project/borgitory/)
[![Read the Docs](https://img.shields.io/readthedocs/borgitory?logo=readthedocs)](https://borgitory.com)

[![borgbackup version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmlapaglia%2FBorgitory%2Frefs%2Fheads%2Fmain%2FDockerfile&search=ARG%20BORGBACKUP_VERSION%3D(.%2B)&replace=%241&logo=borgbackup&label=BorgBackup)](https://borgbackup.readthedocs.io/)
[![rclone version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmlapaglia%2FBorgitory%2Frefs%2Fheads%2Fmain%2FDockerfile&search=ARG%20RCLONE_VERSION%3D(.%2B)&replace=%241&logo=rclone&label=Rclone)](https://rclone.org/)
[![fuse3 version](https://img.shields.io/badge/dynamic/regex?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmlapaglia%2FBorgitory%2Frefs%2Fheads%2Fmain%2FDockerfile&search=ARG%20FUSE3_VERSION%3D(.%2B)&replace=%241&logo=python&label=pfuse3)](https://github.com/libfuse/libfuse)

<img alt="borgitory logo" src="./assets/logo.png" width="400">

Borgitory is a comprehensive web-based management interface for BorgBackup repositories that provides real-time monitoring, automated scheduling, and cloud synchronization capabilities. It offers complete backup lifecycle management including on-demand backups, automated pruning policies, interactive archive browsing with file downloads, and cloud sync to S3-compatible storage via Rclone. The FastAPI powered system features a modern responsive web interface built with HTMX, and Tailwind CSS.

## Quick Start

- full documentation is available at <https://borgitory.com>

### Prerequisites

- **Docker Installation (Recommended)**: Docker with Docker Compose for containerized deployment
- **PyPI Installation**: Python 3.14+ for direct installation from PyPI

### Installation

#### Option 1: Docker Installation (Recommended)

1. **Pull and run the Docker image**

   ```bash
   # Using Docker directly
   docker run -d \
     -p 8000:8000 \
     -v ./data:/app/data \
     -v /path/to/backup/sources:/backup/sources:ro \
     -v /path/to/borg/repos:/repos \
     --cap-add SYS_ADMIN \
     --device /dev/fuse \
     --stop-timeout 60 \
     --name borgitory \
     mlapaglia/borgitory:latest
   ```

   **Or using Docker Compose** (create a `docker-compose.yml`):

   ```yaml
   version: '3.8'
   services:
     borgitory:
       image: mlapaglia/borgitory:latest
       ports:
         - "8000:8000"
       volumes:
         - ./data:/app/data # database and encryption key location
         - /path/to/backup/sources:/sources:ro
         - /path/to/any/backup/repos:/repos:ro
       cap_add:
         - SYS_ADMIN # optional, needed to mount borg archives and browse them
       devices:
         - /dev/fuse # borg uses FUSE to mount archives
       restart: unless-stopped
       stop_grace_period: 1m # time for running backups to pause cleanly on stop
   ```

   ```bash
   docker-compose up -d
   ```

2. **Access the web interface**
   - Open <http://localhost:8000> in your browser
   - Create your first admin account on initial setup

<img width="1237" height="729" alt="image" src="https://github.com/user-attachments/assets/078ce596-3ba2-4b6f-ba3f-c2d8b95e02db" />

#### Option 2: PyPI Installation

Install Borgitory directly from PyPI:

```bash
# Install stable release from PyPI
pip install borgitory

# Start the server
borgitory serve

# Or run with custom settings
borgitory serve --host 0.0.0.0 --port 8000
```

**PyPI Installation Requirements:**

- Python 3.14 or higher
- BorgBackup installed and available in PATH
- Rclone (optional, for cloud sync features)
- FUSE (optional, for browsing archives)

**Windows Requirements:**

- WSL2 (Windows Subsystem for Linux) must be installed and configured
- Inside WSL2, you need:
  - BorgBackup installed (`sudo apt install borgbackup` or similar)
  - Python 3.14+ installed
  - Rclone installed (optional, for cloud sync features)
- BorgBackup does not have a native Windows executable, so WSL2 is required for all backup operations

### Running behind a reverse proxy (HTTPS)

| Variable | Default | Purpose |
|---|---|---|
| `BORGITORY_SECURE_COOKIES` | auto | `true` marks the session cookie `Secure`. Set it when TLS terminates at a proxy; by default the cookie is only `Secure` when Borgitory itself sees an `https` request. |
| `BORGITORY_TRUSTED_ORIGINS` | *(empty)* | Comma-separated origins (e.g. `https://backup.example.com`) allowed to make state-changing requests if your proxy rewrites the `Host` header and your browser does not send `Sec-Fetch-Site`. Not normally needed. |

Borgitory rejects cross-site `POST`/`PUT`/`PATCH`/`DELETE` requests (CSRF protection), and throttles repeated failed logins per client IP.

The container exposes an unauthenticated `GET /health` endpoint for health checks; the image's `HEALTHCHECK` uses it.

### Stopping and restarting

If Borgitory stops while a job is running (a container stop, restart, or image update), the job is paused: the running borg process is interrupted so it can save a checkpoint and release its repository lock, and the tasks left to run are recorded. Borg only checkpoints at the end of the file it is reading; if that takes more than 30 seconds (a large file), borg is stopped without a new checkpoint, still releasing its lock, and the resumed backup continues from its last checkpoint (borg writes one every 30 minutes). On the next start, Borgitory releases any lock the job left behind and resumes it as a new job that runs the remaining tasks (and the pre-job hooks again, if the job still has work to do). A resumed backup reuses the data the checkpoint already saved, so it does not start over.

Docker gives a container 10 seconds to stop before killing it, which may not be enough for borg to save a checkpoint, especially to a remote repository. Give it more time with `stop_grace_period` in Compose or `--stop-timeout` with `docker run` (one minute is enough for Borgitory's own time limits). If the container is killed after the job's pause was saved (the first thing a stop does), the job still resumes on the next start, from the last checkpoint borg saved. If it is killed before that, the job is marked as failed on the next start; check the job history after a forced stop.

If borg does not exit even when terminated, it is killed, and its repository lock stays in place until Borgitory breaks it on the next start.

A job that already had a failed task, or that was interrupted by a crash rather than a stop, is not resumed; it is marked as failed and its repository lock is released.

On startup Borgitory breaks the lock of every repository an interrupted job was using, since a borg process that was killed leaves its lock behind. This assumes Borgitory is the only client using those repositories while it starts: do not share a repository with another machine that may be running borg against it at the same time.

### Development with Docker

`docker-compose.yml` runs the production image. To attach a debugger, layer the development override, which builds the `dev` image target and publishes debugpy on `127.0.0.1:5678` only:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

Python dependencies are pinned with hashes in `requirements.txt` (runtime) and `requirements-dev.txt` (development). After changing dependencies in `pyproject.toml`, regenerate them:

```bash
uv pip compile pyproject.toml --universal --generate-hashes --python-version 3.14 -o requirements.txt
uv pip compile pyproject.toml --extra dev --universal --generate-hashes --python-version 3.14 -o requirements-dev.txt
```

### Remote Repositories (SSH)

Borgitory can back up directly to a repository on a remote borg server, such as BorgBase, a Hetzner Storage Box, or another machine running borg. This keeps an off-site copy that is a separate borg repository rather than an rclone mirror of a local one, so corruption of the local repository does not spread to it. This is not full ransomware protection on its own: a backup that runs after files are encrypted stores the encrypted files, and prune can remove older clean archives. Use append-only mode (below) and a retention policy that keeps older archives.

Remote repositories need an SSH client (`ssh`) on the machine running borg. The Docker image includes one; for PyPI installs, install it alongside borg (for example `sudo apt install openssh-client`).

When creating or importing a repository, enter an `ssh://` URL as the path:

- BorgBase: `ssh://abcd1234@abcd1234.repo.borgbase.com/./repo`
- [ServerCrate](https://servercrate.net/borg-backup-hosting/): `ssh://ACCOUNT@borg.servercrate.net/./repo` (the backup key is append-only)
- Hetzner Storage Box: `ssh://u123456@u123456.your-storagebox.de:23/./backups/repo` (set **Remote Borg Path** to `borg-1.4`)
- Your own server: `ssh://borg@nas.example.com/./borg/repo` (`/./` means relative to the user's home directory)

Paste the SSH private key into the form and add its public key to the server's `authorized_keys`. The key is stored encrypted in the database. The server's host key is trusted on first connection and saved in `<data dir>/ssh/known_hosts`. If the host key later changes deliberately, remove the old entry with `ssh-keygen -R host -f <data dir>/ssh/known_hosts` for port 22, or `ssh-keygen -R "[host]:port" -f <data dir>/ssh/known_hosts` for any other port.

For backups that can't be deleted from the client, restrict the key on the server to append-only mode in `authorized_keys`, for example `command="borg serve --append-only --restrict-to-path /home/borg/repo",restrict ssh-ed25519 AAAA...`. Borgitory can't enforce this itself, and in append-only mode prune and compact won't free space on the server.

Cloud sync only applies to local repositories and is skipped for remote ones.
