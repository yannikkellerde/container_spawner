from container_spawner.docker_cli import DockerResult


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.containers = {}
        self.networks = set()
        self.images = {"container-spawner-proxy:latest", "algoinst_claude:latest"}
        self.log_stdout = ""
        self.log_stderr = ""
        self.fail_next_run = False

    def __call__(self, args, timeout=None):
        self.calls.append(list(args))
        op = args[0]
        if op == "image":
            return DockerResult(0 if args[-1] in self.images else 1, "", "missing image")
        if op == "network":
            return self._network(args[1:])
        if op == "run":
            return self._run(args[1:])
        if op == "inspect":
            container = self.containers.get(args[-1])
            if container is None:
                return DockerResult(1, "", "missing")
            return DockerResult(
                0, f"{container['status']} {container['exit']}\n", ""
            )
        if op == "logs":
            if args[-1] not in self.containers:
                return DockerResult(1, "", "missing")
            return DockerResult(0, self.log_stdout, self.log_stderr)
        if op == "kill":
            container = self.containers.get(args[-1])
            if container is not None:
                container["status"] = "exited"
                container["exit"] = 137
            return DockerResult(0, "", "")
        if op == "rm":
            self.containers.pop(args[-1], None)
            return DockerResult(0, "", "")
        if op == "exec":
            return DockerResult(0, "", "")
        if op == "build":
            image = args[args.index("-t") + 1]
            self.images.add(image)
            return DockerResult(0, "built\n", "")
        if op == "tag":
            source, target = args[1], args[2]
            if source not in self.images:
                return DockerResult(1, "", "missing image")
            self.images.add(target)
            return DockerResult(0, "", "")
        return DockerResult(1, "", f"unexpected {args}")

    def _network(self, args):
        sub = args[0]
        if sub == "inspect":
            return DockerResult(0 if args[-1] in self.networks else 1, "", "missing")
        if sub == "create":
            self.networks.add(args[-1])
            return DockerResult(0, args[-1] + "\n", "")
        if sub == "rm":
            self.networks.discard(args[-1])
            return DockerResult(0, "", "")
        if sub == "connect":
            return DockerResult(0, "", "")
        return DockerResult(1, "", "bad network command")

    def _run(self, args):
        if self.fail_next_run:
            self.fail_next_run = False
            return DockerResult(1, "", "docker run failed")
        name = args[args.index("--name") + 1]
        self.containers[name] = {"status": "running", "exit": 0}
        return DockerResult(0, name + "\n", "")

    def runs_named(self, suffix):
        return [call for call in self.calls if call[0] == "run" and suffix in call]
