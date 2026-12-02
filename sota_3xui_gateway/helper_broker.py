from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from .broker import BrokerManager, BrokerServices
from .broker_render import render_document
from .helper_sanitize import HelperError

LOGGER = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class HelperBroker:
    def __init__(self, helper: Any) -> None:
        self.manager = BrokerManager(
            helper.state_root / "helper",
            BrokerServices(
                api=helper._api(),
                additional=helper.additional_state,
                backup=helper.backups.create,
                backup_state=helper._backup_legacy_client_state,
                public_parameters=helper._additional_public_parameters,
                now=_now,
            ),
        )
        self.helper = helper

    def __getattribute__(self, name: str) -> Any:
        attribute = super().__getattribute__(name)
        if not callable(attribute):
            return attribute
        def guarded(*args: Any, **kwargs: Any) -> Any:
            try:
                return attribute(*args, **kwargs)
            except HelperError:
                raise
            except Exception as exc:
                # The caller only ever receives the typed code, so without this
                # line journald cannot tell a dead panel session apart from a
                # corrupt state file. Class name only: no message, no operands.
                LOGGER.warning("broker.%s failed with %s", name, type(exc).__name__)
                raise HelperError("xui_error") from None
        return guarded

    def server_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.server_list()

    def server_create(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.server_create(params.get("display_name"))

    def client_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_list()

    def client_create(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_create(params)

    def client_attach(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_attach(params.get("client_id"), params.get("group_ids"))

    def client_detach(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_detach(params.get("client_id"), params.get("group_ids"))

    def client_update(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_update(params.get("client_id"), params)

    def client_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_revoke(params.get("client_id"), params.get("confirm"))

    def client_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.client_delete(params.get("client_id"), params.get("confirm"))

    def token_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.token_list()

    def token_create(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.token_create(
            params.get("client_id"),
            params.get("group_ids"),
            params.get("formats"),
            params.get("digest"),
            params.get("expires_at"),
        )

    def token_rotate(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.token_rotate(
            params.get("token_id"), params.get("digest"), params.get("expires_at")
        )

    def token_revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        return self.manager.token_revoke(params.get("token_id"))

    def render(self, params: dict[str, Any]) -> dict[str, Any]:
        client_id = params.get("client_id")
        format_name = params.get("format")
        state = self.manager._state(client_id)
        self.manager._verify(state)
        inbounds = self.helper._api().list_inbounds()
        public = {
            group_id: self.helper._additional_public_parameters(group_id, inbounds)
            for group_id in state.group_ids
        }
        return render_document(state, public, format_name)
