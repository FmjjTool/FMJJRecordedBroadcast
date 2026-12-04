"""Compatibility facade; configuration owns the sole revisioned commit record."""
from . import storage
from .configuration import (
    SCHEMA_VERSION, DEFAULT_MIXED_PORT, DEFAULT_API_PORT, DEFAULT_TEST_URL,
    GROUP_NAME, MODES, MODE_LABELS, PROVIDER_KINDS,
    proxy_dir, bin_dir, providers_dir, settings_path, runtime_path, provider_path,
    log_path, defaults, normalize, load, hold_revision, save, update,
)
