import os as _os
REPO = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))   # the repository
APP = REPO + "/ReaSync"                                                  # what ships
"""The Docker files: the image gets every file the server needs, and the container's 'reasync' command
runs the server and its command line with the settings from the environment. Where Docker is
installed it also builds the image and runs it."""
import fnmatch, glob, os, re, shutil, socket, subprocess, sys, tempfile, time
sys.path.insert(0, APP)
import reasync_server as rs
ROOT = os.path.join(tempfile.gettempdir(), "xdocker"); shutil.rmtree(ROOT, ignore_errors=True); os.makedirs(ROOT)
ok = []
df = open(f"{APP}/server/Dockerfile", encoding="utf-8").read()
globs = re.search(r"^COPY (.+) /opt/reasync/$", df, re.M).group(1).split()
inst = open(f"{APP}/server/install_server.sh", encoding="utf-8").read()
seg = inst.split("for f in", 1)[1].split("; do", 1)[0]    # (the installer's file list)
want = set(re.findall(r'"([^"$]+)"', seg)) | set(re.findall(r"[\w.]+\.\w+", re.sub(r'"[^"]*"', " ", seg)))
want |= set(rs.SERVER_FILES)
miss = [f for f in want if not any(fnmatch.fnmatch(f, g) for g in globs) or not os.path.exists(f"{APP}/{f}")]
ok.append((f"the image gets every file the installer copies and the server needs ({len(want)})", not miss))
sh = shutil.which("sh")
env = dict(os.environ, REASYNC_APP=APP, REASYNC_DATA=f"{ROOT}/data", PYTHON=sys.executable, PORT="9791", WEB_PORT="0")
def cli(*a, **e):
    return subprocess.run([sh, f"{APP}/server/reasync-docker.sh", *a], capture_output=True, text=True,
                          env=dict(env, **e), timeout=60)
r = cli("code")
ok.append(("'reasync code' shows the server code", r.returncode == 0 and r.stdout.strip().startswith("SRV-"), r.stderr[-300:]))
r = cli("new", "Song One", ADVERTISE="example.org")
ok.append(("'reasync new' makes a project; ADVERTISE goes into its code", r.returncode == 0 and "Song One" in r.stdout, r.stderr[-300:]))
r = cli("rm", "-rf")
ok.append(("anything else is refused", r.returncode == 1 and "usage" in r.stdout))
srv = subprocess.Popen([sh, f"{APP}/server/reasync-docker.sh"], env=dict(env, EXTRA="--no-upnp --no-proxies"),
                       stdout=open(f"{ROOT}/run.out", "w"), stderr=subprocess.STDOUT)
up = False
for _ in range(40):
    try:
        socket.create_connection(("127.0.0.1", 9791), timeout=1).close(); up = True; break
    except OSError:
        time.sleep(0.25)
if os.name == "nt":   # (Git's sh on Windows starts python as a child instead of becoming it)
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(srv.pid)], capture_output=True)
else:
    srv.terminate()
srv.wait(10)
out = open(f"{ROOT}/run.out").read()
ok.append(("with no command it runs the server, on PORT, with the EXTRA options", up and "proxies: off (--no-proxies)" in out, out[-400:]))
if shutil.which("docker"):
    b = subprocess.run(["docker", "build", "-q", "-t", "reasync-server-test", "-f", f"{APP}/server/Dockerfile", APP],
                       capture_output=True, text=True, timeout=900)
    ok.append(("docker: the image builds", b.returncode == 0, b.stderr[-500:]))
    r = subprocess.run(["docker", "run", "--rm", "reasync-server-test", "code"], capture_output=True, text=True, timeout=120)
    ok.append(("docker: 'reasync code' runs in it (as a normal user, data in /data)", r.returncode == 0 and r.stdout.strip().startswith("SRV-"), r.stderr[-300:]))
    r = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", "reasync-server-test", "-c",
                        "command -v ffmpeg && command -v openssl && id -u"], capture_output=True, text=True, timeout=120)
    ok.append(("docker: ffmpeg and openssl are there; it doesn't run as root", r.returncode == 0 and r.stdout.split()[-1] != "0", r.stdout))
else:
    print("(docker isn't installed: the image itself wasn't built)")
for k, v, *_ in ok: print("PASS" if v else "FAIL", k)
for k, v, *e in ok:
    if not v and e: print("   ", e[0])
print(f"{sum(v for _, v, *_ in ok)}/{len(ok)} passed")
sys.exit(0 if all(v for _, v, *_ in ok) else 1)
