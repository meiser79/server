"""Setup flow for the teddyCloud CFW player provider."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import AbortFlow, SetupFlowError

from .constants import CONF_TEDDYCLOUD_INSTANCE

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

TEDDYCLOUD_DOMAIN = "teddycloud"


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: pick the teddyCloud music provider whose connection is used."""
    instances = [
        (provider.instance_id, provider.name)
        for provider in session.mass.providers
        if provider.domain == TEDDYCLOUD_DOMAIN
    ]
    if not instances:
        raise AbortFlow("no_teddycloud")
    default_instance = str(
        session.context.setup_data.get(CONF_TEDDYCLOUD_INSTANCE) or instances[0][0]
    )
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        entry = ConfigEntry(
            key=CONF_TEDDYCLOUD_INSTANCE,
            type=ConfigEntryType.STRING,
            required=True,
            default_value=default_instance,
            options=[
                ConfigValueOption(title=name, value=instance_id) for instance_id, name in instances
            ],
        )
        submitted = await session.form(
            [ConfigEntry(key="label", type=ConfigEntryType.LABEL), entry],
            step_id="user",
            errors=errors,
            last_step=True,
        )
        default_instance = str(submitted[CONF_TEDDYCLOUD_INSTANCE])
        try:
            await session.finish({CONF_TEDDYCLOUD_INSTANCE: default_instance})
            return
        except SetupFlowError as err:
            errors = {"base": err}
