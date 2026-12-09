from io import StringIO
import fileinput
from http.cookiejar import CookieJar
import os
from pathlib import Path
import sys
import time
from typing import TextIO

import requests
import jinja2
from yaspin import yaspin, Spinner

PortMap = list[dict[str, str]]


class IstaxError(Exception):
    def __init__(self, message):
        super().__init__(message)


class Istax:
    host: str

    def __init__(
        self, host: str, username: str, password: str, proxy: str, quiet: bool = True
    ):
        self.ll = IstaxLowLevel(host, username, password, proxy)
        self.host = host
        self.quiet = quiet

    def upload(
        self,
        files: list[str],
        dry_run: bool = False,
        merge: bool = False,
        filename: str = "running-config",
    ) -> None:
        paths = self.expand_paths(files)

        # Concat inputs and insure only one end statement
        config = StringIO()
        for line in fileinput.input(paths):
            if line != "end\n":
                config.write(line)
        config.write("end\n")
        config.seek(0)

        if dry_run:
            ports = self.dummy_port_map()
        else:
            with Progress("logging in", self.quiet):
                self.ll.login()
            with Progress("fetching port map", self.quiet):
                ports = self.ll.get_port_map()

        config = self.render_config(ports, config)

        if dry_run:
            print(config.read())
        else:
            with Progress("uploading config", self.quiet):
                self.ll.config_upload(filename, merge, config)
            if filename == "running-config":
                with Progress("activating config", self.quiet):
                    self.ll.config_activate_status()

    def activate(self, filename: str):
        with Progress("logging in", self.quiet):
            self.ll.login()
        with Progress("activating config", self.quiet):
            self.ll.config_activate(filename)

    def download(self, filename: str):
        with Progress("logging in", self.quiet):
            self.ll.login()
        with Progress("downloading config", self.quiet):
            self.ll.config_download(filename)

    def search_path(self):
        project_root = self.get_project_root()
        return os.path.join(project_root, "scenarios", "istax")

    def render_config(self, ports: PortMap, config) -> StringIO:
        search_path = self.search_path()
        loader = jinja2.FileSystemLoader(search_path)
        environment = jinja2.Environment(loader=loader, trim_blocks=True, keep_trailing_newline=True)
        template = environment.from_string(config.read())
        data = {"hostname": self.host, "ports": ports}
        rendered_template = template.render(data)
        return StringIO(rendered_template)

    def get_project_root(self):
        for p in Path(__file__).parents:
            if (p / ".git").is_dir():
                return p

        raise RuntimeError("Could not find project root")

    def dummy_port_map(self) -> PortMap:
        return [{"name": f"DummyEthernet 1/{i}"} for i in range(1, 10)]

    def expand_paths(self, paths: list[str]) -> list[str]:
        """
        Expand paths relative to cwd then relative to search path.
        """
        search_path = self.search_path()

        paths = [Path(path) for path in paths]
        for i, path in enumerate(paths):
            if path.is_absolute():
                if not path.is_file():
                    raise OSError(f"path '{path}' is not a file")
            elif path.is_file():
                # path relative to cwd: use as is
                pass
            else:
                search_relative_path = Path(search_path) / path
                if search_relative_path.is_file():
                    paths[i] = search_relative_path
                else:
                    raise OSError(f"path '{path}' not found")

        return paths

    def list_config_files(self) -> list[dict]:
        """Lists every config file currently stored on the switch (e.g.
        "running-config", "startup-config", or any other named file
        previously uploaded via upload(..., filename=...)), each as
        {"FileName": str, "Bytes": int, "ModifiedTime": str,
        "Attribute": str} (field names as returned by the switch's own
        icfg.status.file.get JSON-RPC call -- "rw"/"r" Attribute means
        writable/read-only respectively). Does NOT call login() itself --
        same convention as get_psfp_gate_status() below; callers that
        haven't already authenticated this session (e.g. via a prior
        upload()/download() call) should call self.ll.login() first."""
        result = self.ll._json_rpc_call("icfg.status.file.get")
        return [entry["val"] for entry in result]

    def get_psfp_gate_status(self):
        result = self.ll._json_rpc_call("psfp.status.gate.get")
        status = [
            {
                "GateClosedDueToInvalidRx": entry["val"]["GateClosedDueToInvalidRx"],
                "GateClosedDueToOctetsExceeded": entry["val"]["GateClosedDueToOctetsExceeded"],
            }
            for entry in result
        ]
        return status

    def clear_psfp_gate_closed_due_to_invalid_rx(self, stream_id: int):
        self.ll._json_rpc_call(
            "psfp.control.gate_clear.set",
            stream_id,
            {"ClearGateClosedDueToInvalidRx": True},
        )

    def clear_psfp_gate_closed_due_to_octets_exceeded(self, stream_id: int):
        self.ll._json_rpc_call(
            "psfp.control.gate_clear.set",
            stream_id,
            {"ClearGateClosedDueToOctetsExceeded": True},
        )


class Progress:
    class DevNull:
        closed = False

        def write(*args):
            pass

        def isatty(self):
            return True

        def flush(self):
            pass

    def __init__(self, text, quiet):
        if quiet:
            stream = self.DevNull()
        else:
            stream = sys.stderr
        self.spinner = yaspin(text=text, color="blue", stream=stream)

    def __enter__(self) -> Spinner:
        self.spinner.start()
        return self.spinner

    def __exit__(self, type, value, traceback) -> bool:
        if type is IstaxError:
            self.spinner.red.fail()
            return False
        elif type:
            self.spinner.red.fail()
            return False
        else:
            self.spinner.green.ok()
            return True


class IstaxLowLevel:
    session: requests.Session
    host: str
    username: str
    password: str

    def __init__(self, host: str, username: str, password: str, proxy: str | None):
        self.session = self.create_session(proxy)
        self.host = host
        self.username = username
        self.password = password

    def create_session(self, proxy: str | None) -> requests.Session:
        session = requests.Session()
        session.cookies = CookieJar()

        if proxy:
            proxies = {
                "http": proxy,
                "https": proxy,
            }
            session.proxies.update(proxies)

        # requests' own default HTTPAdapter caps this session at 10
        # concurrent connections -- too small for a caller that fans
        # out many calls against ONE Istax instance concurrently (e.g.
        # tnet_integrated_demo's demo_state.py seeding a mock from a
        # real switch's full per-port config, one JSON-RPC call per
        # port, run concurrently via asyncio.gather()): confirmed live
        # that this silently drops calls past the 10th in flight
        # ("Connection pool is full, discarding connection"), which
        # then raises with an EMPTY exception message, not an HTTP
        # error, making the real cause easy to miss. 20 (not a round
        # guess) matches that caller's own real concurrency ceiling --
        # every one of its calls runs via asyncio's default
        # ThreadPoolExecutor, shared process-wide and capped at
        # min(32, cpu_count()+4) <= 32 threads total, with headroom.
        adapter = requests.adapters.HTTPAdapter(pool_maxsize=20)
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        return session

    def config_upload(self, filename: str, merge: bool, config: TextIO):
        data = {
            "file_name": filename,
            "merge": str(merge).lower(),
        }

        files = {
            "source_file": config,
        }
        response = self.session.post(
            f"http://{self.host}/config/icfg_conf_upload", data=data, files=files
        )
        if response.status_code != 200:
            raise IstaxError(
                f"config upload to '{self.host}' failed with HTTP "
                f"{response.status_code}:\n{response.text.strip()}"
            )

    def login(self):
        data = {
            "user": self.username,
            "password": self.password,
        }

        response = self.session.post(f"http://{self.host}/login", data=data)
        if response.status_code != 200:
            raise IstaxError(f"unable to login to '{self.host}'")

    def config_activate(self, filename: str):
        data = {
            "file_name": filename,
        }

        self.session.post(f"http://{self.host}/config/icfg_conf_activate", data=data)

        self.config_activate_status()

    def config_download(self, filename: str):
        data = {
            "file_name": filename,
        }

        response = self.session.post(
            f"http://{self.host}/config/icfg_conf_download", data=data
        )
        print(response.text)

    def config_activate_status(self):
        # Only "DONE" ends this loop successfully. Everything else
        # (the known "<html>" loading page, but also e.g. "RUN" --
        # confirmed live, a legitimate transient "actively applying
        # the config" state this code didn't previously know about,
        # with a second line of ordinary boot/startup console chatter
        # riding along that's irrelevant here since only the first
        # line is ever inspected) just keeps retrying until the same
        # timeout already in place below. This is deliberately NOT an
        # enumerated whitelist of known-transient states: the failure
        # this fixes is sporadic and not reliably reproducible on
        # demand, so the fix needs to be robust against OTHER
        # not-yet-seen transient responses too, not just the one
        # that's been observed so far. The timeout raising on
        # exhaustion is what still protects against a genuinely
        # stuck/failed activation -- nothing here is unbounded.
        timeout = time.time() + 90
        while True:
            try:
                response = self.session.get(
                    f"http://{self.host}/config/icfg_conf_activate", timeout=1
                )
            except requests.Timeout:
                if time.time() > timeout:
                    raise IstaxError("timed out waiting for response")
                time.sleep(3)
                continue
            firstline = response.text.partition("\n")[0]
            if firstline == "DONE":
                break
            if time.time() > timeout:
                raise IstaxError(f"timed out waiting for response (last status: {firstline!r})")
            time.sleep(3)

    def _json_rpc_call(self, method: str, *args):
        data = {
            "method": method,
            "id": "jsonrpc",
            "params": args,
        }

        # WORKAROUND: IStaX returns a bad response header (extraneous and malformed
        # HTTP status line).  This causes urllib to raise an internal exception
        # before it parses the content-length.  Because of this, the post call
        # below blocks until TCP timeout which takes a few seconds.  We can work
        # around this by forcing the server to close the connection after
        # responding with the following header.
        headers = {"Connection": "close"}

        response = self.session.post(
            f"http://{self.host}/json_rpc", json=data, headers=headers
        )

        data = response.json()
        return data["result"]

    def _json_rpc_batch_call(self, calls: list[tuple[str, tuple]]) -> list:
        """Batched counterpart of _json_rpc_call() -- sends N (method,
        params) pairs in ONE HTTP POST (a JSON-RPC 2.0 "Batch" request:
        a JSON array of request objects instead of one object) instead
        of N individual round trips, and returns their results as a
        list in the SAME order `calls` was given. Confirmed live
        against a real switch (mchp_ev23x71a) that this is supported
        and returns byte-identical per-call results to the single-call
        path -- each individual call's own cost (confirmed anywhere
        from ~0.01s to ~2s depending on method) is otherwise dominated
        by per-request HTTP/connection overhead more than the switch's
        own work, which a batch collapses to one round trip's worth.

        Matches each response entry back to its own request by the
        `id` field -- NOT by response array order. The JSON-RPC 2.0
        spec doesn't guarantee a server preserves request order in its
        own response array, even though this switch's own firmware
        happened to in every case tested here; matching by id means a
        future firmware/vendor difference fails loudly (a missing id)
        instead of silently pairing a method with the wrong result.

        Raises IstaxError if any individual call in the batch returned
        a non-null `error` field, naming which method failed --
        `_json_rpc_call()` itself has no equivalent error-checking at
        all (same behavior preserved there, unchanged), but batching
        makes this matter more: a caller firing many unrelated `.get`
        calls in one batch has no other way to tell which one failed
        without this check.

        `calls=[]` returns `[]` immediately, with no HTTP call at all
        -- a caller that computed an empty batch (e.g. every key
        already cached) doesn't need its own guard for this."""
        if not calls:
            return []

        request_ids = [str(i) for i in range(len(calls))]
        batch = [
            {"method": method, "id": request_id, "params": list(args)}
            for request_id, (method, args) in zip(request_ids, calls)
        ]

        # Same Connection: close workaround _json_rpc_call() above uses
        # -- see that method's own comment for why (IStaX's own
        # malformed HTTP status line otherwise blocks urllib until TCP
        # timeout).
        headers = {"Connection": "close"}
        response = self.session.post(
            f"http://{self.host}/json_rpc", json=batch, headers=headers
        )
        entries = response.json()
        by_id = {entry["id"]: entry for entry in entries}

        results = []
        for request_id, (method, _args) in zip(request_ids, calls):
            entry = by_id.get(request_id)
            if entry is None:
                raise IstaxError(
                    f"batch response missing a result for request id "
                    f"{request_id!r} (method {method!r})"
                )
            if entry.get("error") is not None:
                raise IstaxError(
                    f"batch call to {method!r} failed: {entry['error']!r}"
                )
            results.append(entry["result"])
        return results

    def get_port_map(self) -> PortMap:
        result = self._json_rpc_call("port.namemap.get")
        ports = [self.transform_port_name(entry["key"]) for entry in result]
        return ports

    def transform_port_name(self, name: str) -> dict[str, str]:
        (speed, index) = name.split()
        match speed:
            case "Gi":
                return {"name": f"GigabitEthernet {index}"}
            case "10G":
                return {"name": f"10GigabitEthernet {index}"}
            case _:
                raise
