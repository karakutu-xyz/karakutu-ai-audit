"""Environment defaults and persisted local overrides for archive intake only."""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class PollValues:
    polling_enabled: bool
    interval_minutes: int
    lookback_days: int
    auto_audit_enabled: bool
    auto_audit_max_per_poll: int


class PollControls:
    def __init__(self, settings, store):
        self.defaults = asdict(PollValues(
            polling_enabled=settings.poll_interval_minutes > 0,
            # Zero disables scheduling by default; an enabled schedule needs a duration.
            interval_minutes=settings.poll_interval_minutes or 5,
            lookback_days=settings.poll_lookback_days,
            auto_audit_enabled=settings.auto_audit_enabled,
            auto_audit_max_per_poll=settings.auto_audit_max_per_poll,
        ))
        self.overrides = store.poll_overrides()
        self.reasons = store.poll_override_reasons()

    @property
    def effective(self):
        return PollValues(**{**self.defaults, **self.overrides})

    def describe(self):
        values = asdict(self.effective)
        return {name: {"value": values[name], "default": default,
                       "source": "ui" if name in self.overrides else "env"}
                for name, default in self.defaults.items()}

    @property
    def auto_audit_pause_reason(self):
        """Why the service switched auto-audit off itself, else None."""
        return self.reasons.get("auto_audit_enabled")

    def apply(self, values, reset=None, reason=None):
        """Mirror a saved Store.update_poll_overrides call."""
        if reset is not None:
            self.overrides, self.reasons = (
                {name: value for name, value in saved.items()
                 if reset and name not in reset}
                for saved in (self.overrides, self.reasons))
        self.overrides.update(values)
        for name in values:
            self.reasons.pop(name, None)
            if reason is not None:
                self.reasons[name] = reason
