"""The agent's side of a job's `ask` server, for the fake agents and the tests that call the server themselves."""
import json
import queue
import subprocess
import threading


class Client:
    """One server process and the calls to it. Responses are read by a thread, so calls can overlap."""

    def __init__(self, command, args, **popen):
        self.proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **popen)
        self.answers = {}  # request id -> a queue that gets its response
        self.sequence = 0
        self.printed = []  # every line, as it came
        self.writing = threading.Lock()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.proc.stdout:
            self.printed.append(line)
            message = json.loads(line)
            self.answers[message["id"]].put(message)
        for waiting in list(self.answers.values()):
            waiting.put(None)  # the server is gone

    def write(self, message):
        with self.writing:
            self.proc.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
            self.proc.stdin.flush()

    def send(self, method, params=None):
        """Send a request and return its id."""
        self.sequence += 1
        self.answers[self.sequence] = queue.Queue()
        self.write({"id": self.sequence, "method": method, "params": params or {}})
        return self.sequence

    def response(self, ident, timeout=20):
        """The response to a request, None when the server ended without one. Raises queue.Empty after `timeout`."""
        return self.answers[ident].get(timeout=timeout)

    def request(self, method, params=None):
        return self.response(self.send(method, params))

    def initialize(self):
        """As an agent does before its first turn. Returns the names of the server's tools."""
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "fake", "version": "1"}})
        self.write({"method": "notifications/initialized"})
        return [tool["name"] for tool in self.request("tools/list")["result"]["tools"]]

    def ask(self, question):
        return self.send("tools/call", {"name": "ask", "arguments": {"question": question}})

    def result(self, ident, timeout=20):
        """(text, whether it is an error) of a call, or None when the server ended without a response."""
        message = self.response(ident, timeout)
        return message and (message["result"]["content"][0]["text"], message["result"]["isError"])

    def cancel(self, ident):
        self.write({"method": "notifications/cancelled", "params": {"requestId": ident, "reason": "interrupted"}})

    def close(self):
        """End the server as an agent does, by closing its input."""
        self.proc.stdin.close()
        self.proc.wait(20)
        self.reader.join(20)
        self.proc.stdout.close()

    def kill(self):
        self.proc.kill()
        self.close()
