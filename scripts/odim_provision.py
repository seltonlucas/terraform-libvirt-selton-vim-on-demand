# Run the clean-VM provisioning script on the target node over the readiness gate's SSH path.
import subprocess
import time
from .odim_guard import SSHProbe

TAIL_LINES = 40
REMOTE_SCRIPT = "/tmp/odim-guest-provision.sh"


class Provisioner(SSHProbe):
    def __init__(self, address, user="packer", via="proxy", identity=None, password=None, runner=None):
        super().__init__(address, user=user, minimum=1, via=via, identity=identity, password=password, runner=runner)
        # Provisioning runs for many minutes: keep the connection alive and detect a dead peer.
        self.command[-1:-1] = ["-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]

    def wait_for_ssh(self, timeout, interval=10, clock=time.monotonic, sleep=time.sleep):
        deadline = clock() + timeout
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                return False
            try:
                response = self.runner([*self.command, "true"], capture_output=True, text=True, timeout=min(remaining, 30), env=self.environment)
                if response.returncode == 0:
                    return True
            except (subprocess.TimeoutExpired, OSError):
                pass
            sleep(min(interval, max(0, deadline - clock())))

    def run(self, script, timeout):
        # Upload first, then run with stdin closed so no command can consume the script.
        try:
            upload = self.runner([*self.command, "umask 077; cat > " + REMOTE_SCRIPT], capture_output=True, text=True, timeout=min(timeout, 60), env=self.environment, input=script)
            if upload.returncode != 0:
                return {"status": "failed", "returncode": upload.returncode, "reason": "upload_failed"}
            response = self.runner([*self.command, "bash " + REMOTE_SCRIPT + " </dev/null"], capture_output=True, text=True, timeout=timeout, env=self.environment)
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "returncode": None}
        except OSError:
            return {"status": "failed", "returncode": None, "reason": "ssh_unavailable"}
        tail = (response.stdout or "").splitlines()[-TAIL_LINES:]
        return {"status": "provisioned" if response.returncode == 0 else "failed", "returncode": response.returncode, "output_tail": tail}
