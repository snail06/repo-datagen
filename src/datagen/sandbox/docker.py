"""Docker 沙箱：资源与网络受限的一次性容器。规模化时可换成 K8s / Modal / Daytona 实现同一接口。"""
from __future__ import annotations

import subprocess


class DockerSandbox:
    def __init__(self, network: str = "none", cpus: str = "2", memory: str = "4g", timeout: int = 900):
        self.network, self.cpus, self.memory, self.timeout = network, cpus, memory, timeout

    def build(self, context_dir: str, tag: str) -> str:
        exists = subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0
        if not exists:
            subprocess.run(["docker", "build", "-t", tag, context_dir], check=True, capture_output=True)
        return tag

    def run(self, image: str, script: str, mounts: dict[str, str] | None = None,
            timeout: int | None = None) -> tuple[int, str]:
        cmd = ["docker", "run", "--rm", f"--network={self.network}", f"--cpus={self.cpus}",
               f"--memory={self.memory}", "-w", "/workspace"]
        for host, ctn in (mounts or {}).items():
            cmd += ["-v", f"{host}:{ctn}"]
        cmd += [image, "bash", "-lc", script]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout or self.timeout)
            return p.returncode, (p.stdout + p.stderr)[-20000:]
        except subprocess.TimeoutExpired:
            return 124, "timeout"
