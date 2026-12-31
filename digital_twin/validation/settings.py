import os
from dataclasses import asdict, dataclass


def flag(name, default=True):
    value = os.getenv('TWIN_' + name, str(default)).lower().strip()
    if value not in {'true', 'false', '1', '0', 'yes', 'no', 'on', 'off'}:
        raise ValueError(f'Invalid boolean TWIN_{name}')
    return value in {'true', '1', 'yes', 'on'}


@dataclass(frozen=True)
class Settings:
    selective: bool
    conflicts: bool
    incremental: bool
    defer_preview: bool
    reuse: bool
    events: bool
    evidence_seconds: int

    @classmethod
    def read(cls):
        ttl = int(os.getenv('TWIN_EVIDENCE_SECONDS', '600'))
        if not 1 <= ttl <= 3600:
            raise ValueError('TWIN_EVIDENCE_SECONDS must be between 1 and 3600')
        selective = flag('SELECTIVE_VALIDATION')
        return cls(
            selective,
            flag('CONFLICT_SCREEN') and selective,
            flag('INCREMENTAL_GRAPH'),
            flag('DEFER_PREVIEW') and selective,
            flag('REUSE_EVIDENCE') and selective,
            flag('EVENT_SYNC'),
            ttl,
        )

    def public(self):
        return asdict(self)
