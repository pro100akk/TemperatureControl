"""Common device metadata."""

from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .version import VERSION


class ComfortEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    @property
    def available(self):
        return self.coordinator.active and self.coordinator.decision is not None and super().available

    def __init__(self, coordinator, key):
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=coordinator.config["name"], manufacturer="Apartment Comfort",
            model="Virtual apartment controller", sw_version=VERSION,
        )
