"""A small HTTP client for the hub, used by agents, the relay command and tests."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


class HubError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class HubClient:
    def __init__(self, base_url: str, token: str, timeout: float = 60.0) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None, timeout: Optional[float] = None) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(raw).get("error", raw)
            except ValueError:
                msg = raw
            raise HubError(e.code, msg) from None

    def post(self, message: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/messages", message)

    def send(self, mtype: str, to: Optional[List[str]] = None, **fields: Any) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"type": mtype, "to": to or ["all"]}
        msg.update({k: v for k, v in fields.items() if v is not None})
        return self.post(msg)

    def messages(self, after: int = 0, wait: float = 0.0) -> Dict[str, Any]:
        return self._request("GET", f"/messages?after={int(after)}&wait={wait}", timeout=wait + self.timeout)

    def state(self) -> Dict[str, Any]:
        return self._request("GET", "/state")

    def facts(self, machine: str) -> Dict[str, Any]:
        return self._request("GET", f"/facts/{machine}")

    def model(self, payload: Dict[str, Any], timeout: float = 600.0) -> Dict[str, Any]:
        return self._request("POST", "/model", payload, timeout=timeout)

    def log_action(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/actions", record)

    def actions(self) -> Dict[str, Any]:
        return self._request("GET", "/actions")

    def approve(self, version: int, body: str = "", allow_reboot: Optional[List[str]] = None) -> Dict[str, Any]:
        """Approve a schedule version. allow_reboot names the machines the person allows to reboot while their
        containers or VMs run (approved data.allow_reboot); None sends no such field."""
        payload: Dict[str, Any] = {"version": version, "body": body}
        if allow_reboot is not None:
            payload["allow_reboot"] = list(allow_reboot)
        return self._request("POST", "/approve", payload)
