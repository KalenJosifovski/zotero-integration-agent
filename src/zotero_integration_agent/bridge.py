"""Communicate with the local Zotero Integration Bridge plugin."""

import json
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlencode, urlparse


class BridgeError(RuntimeError):
    """Signal that the local Zotero bridge could not satisfy a request."""


@dataclass(frozen=True, slots=True)
class ZoteroItem:
    """Represent one regular Zotero item returned by the bridge."""

    library_id: int
    item_key: str
    title: str
    creators: list[dict[str, str]]
    fields: dict[str, str]
    tags: list[str]
    attachments: list[dict[str, str]]
    item_type: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, object]) -> "ZoteroItem":
        """Create item from bridge JSON.

        :param raw: bridge response item object
        :returns: parsed Zotero item
        :raises BridgeError: response does not have expected shape
        """
        try:
            library_id = int(raw["library_id"])
            item_key = str(raw["item_key"])
            title = str(raw["title"])
            creators = list(raw["creators"])
            fields = dict(raw["fields"])
            tags = list(raw["tags"])
            attachments = list(raw["attachments"])
        except (KeyError, TypeError, ValueError) as error:
            raise BridgeError("bridge returned an invalid item") from error
        return cls(
            library_id=library_id,
            item_key=item_key,
            title=title,
            creators=[dict(creator) for creator in creators],
            fields={str(key): str(value) for key, value in fields.items()},
            tags=[str(tag) for tag in tags],
            attachments=[dict(attachment) for attachment in attachments],
            item_type=str(raw.get("item_type", "")),
        )


@dataclass(frozen=True, slots=True)
class QueuedItems:
    """Represent separately bounded ordinary and retry queue entries."""

    pending: list[ZoteroItem]
    retry: list[ZoteroItem]


class BridgeClient:
    """Call token-authenticated endpoints exposed by the Zotero plugin."""

    def __init__(self, base_url: str, token: str):
        """Initialise client.

        :param base_url: loopback bridge base URL
        :param token: bridge authentication token
        """
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or not parsed.hostname:
            raise ValueError("bridge URL must be an HTTP URL with a hostname")
        self._host = parsed.hostname
        self._port = parsed.port or 80
        self._base_path = parsed.path.rstrip("/")
        self._token = token

    def queued_items(self, limit: int = 25) -> QueuedItems:
        """Return separately bounded pending and retry Zotero items.

        :param limit: maximum number of pending items to return
        :returns: ordinary pending and retry items in Zotero creation order
        :raises BridgeError: bridge request fails
        """
        payload = self._post("pending", {"limit": limit})
        pending = payload.get("items")
        retry = payload.get("retry_items", [])
        if not isinstance(pending, list) or not isinstance(retry, list):
            raise BridgeError("bridge queue response does not contain item lists")
        return QueuedItems(
            pending=[ZoteroItem.from_mapping(item) for item in pending],
            retry=[ZoteroItem.from_mapping(item) for item in retry],
        )

    def needs_fulltext_items(self, limit: int = 500) -> list[ZoteroItem]:
        """Return items currently awaiting a qualifying local source.

        :param limit: maximum number of needs-fulltext items to return
        :returns: items in Zotero creation order
        :raises BridgeError: bridge request fails
        """
        payload = self._post("needs-fulltext", {"limit": limit})
        items = payload.get("items")
        if not isinstance(items, list):
            raise BridgeError(
                "bridge needs-fulltext response does not contain an item list"
            )
        return [ZoteroItem.from_mapping(item) for item in items]

    def apply(
        self,
        item: ZoteroItem,
        subject_tags: list[str],
        workflow_tag: str,
        pointer_html: str | None = None,
    ) -> None:
        """Apply agent-owned Zotero changes in one plugin transaction.

        :param item: Zotero item to update
        :param subject_tags: canonical subject tags to add
        :param workflow_tag: replacement `ai/*` state
        :param pointer_html: optional compact Obsidian pointer note HTML
        :raises BridgeError: bridge request fails
        """
        payload: dict[str, object] = {
            "library_id": item.library_id,
            "item_key": item.item_key,
            "subject_tags": subject_tags,
            "workflow_tag": workflow_tag,
        }
        if pointer_html is not None:
            payload["pointer_html"] = pointer_html
        self._post("apply", payload)

    def setup(self, token: str) -> None:
        """Register first bridge token in the Zotero plugin.

        :param token: random token generated by local worker setup
        :raises BridgeError: bridge is unavailable or already configured differently
        """
        self._post("setup", {"token": token}, include_token=False)

    def _get(self, endpoint: str, parameters: dict[str, str]) -> dict[str, object]:
        """Issue authenticated GET request.

        :param endpoint: bridge endpoint suffix
        :param parameters: URL query parameters
        :returns: parsed JSON response
        :raises BridgeError: request fails
        """
        parameters["token"] = self._token
        return self._request("GET", endpoint, urlencode(parameters), None)

    def _post(
        self,
        endpoint: str,
        payload: dict[str, object],
        *,
        include_token: bool = True,
    ) -> dict[str, object]:
        """Issue JSON POST request.

        :param endpoint: bridge endpoint suffix
        :param payload: JSON request body
        :param include_token: include configured authentication token
        :returns: parsed JSON response
        :raises BridgeError: request fails
        """
        request = dict(payload)
        if include_token:
            request["token"] = self._token
        return self._request("POST", endpoint, None, json.dumps(request))

    def _request(
        self,
        method: str,
        endpoint: str,
        query: str | None,
        body: str | None,
    ) -> dict[str, object]:
        """Send one bridge request and parse JSON response.

        :param method: HTTP method
        :param endpoint: endpoint suffix
        :param query: encoded query string, if any
        :param body: JSON request body, if any
        :returns: parsed JSON object
        :raises BridgeError: response is unavailable, unsuccessful, or malformed
        """
        path = f"{self._base_path}/{endpoint}"
        if query:
            path = f"{path}?{query}"
        connection = HTTPConnection(self._host, self._port, timeout=15)
        try:
            connection.request(
                method,
                path,
                body=body,
                headers={"Content-Type": "application/json"} if body else {},
            )
            response = connection.getresponse()
            text = response.read().decode("utf-8")
        except (HTTPException, OSError) as error:
            raise BridgeError(f"cannot reach Zotero bridge: {error}") from error
        finally:
            connection.close()
        if response.status >= 400:
            raise BridgeError(f"Zotero bridge returned HTTP {response.status}: {text}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as error:
            raise BridgeError("Zotero bridge returned invalid JSON") from error
        if not isinstance(payload, dict):
            raise BridgeError("Zotero bridge response must be an object")
        return payload
