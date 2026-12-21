"""Adapt cosmetic PlatformEntry differences without dropping any security hook."""
from dataclasses import fields
from inspect import signature


class IncompatibleHermes(RuntimeError):
    pass


_COSMETIC = frozenset({'emoji', 'display_tier', 'dashboard_label', 'dashboard_description'})
_REQUIRED = frozenset({
    'name', 'label', 'adapter_factory', 'check_fn', 'validate_config', 'is_connected',
    'env_enablement_fn', 'trusted_inbound', 'allowlist_suppresses_pairing',
    'allow_update_command', 'cron_deliver_env_var', 'parse_target_ref_fn',
    'validate_target_ref_fn', 'max_message_length',
})


def platform_options(entry_type, requested):
    available = {field.name for field in fields(entry_type) if field.init}
    missing = (_REQUIRED - requested.keys()) | (requested.keys() - available - _COSMETIC)
    if missing:
        raise IncompatibleHermes('Required platform fields unavailable: ' + ', '.join(sorted(missing)))
    if (requested['trusted_inbound'] is not False or requested['allow_update_command'] is not False
            or requested['allowlist_suppresses_pairing'] is not True
            or requested['cron_deliver_env_var'] != 'WN_CRON_HOME'):
        raise IncompatibleHermes('Unsafe WeChat Native platform policy')
    for key in ('adapter_factory', 'check_fn', 'validate_config', 'is_connected',
                'env_enablement_fn', 'parse_target_ref_fn', 'validate_target_ref_fn'):
        if not callable(requested[key]):
            raise IncompatibleHermes('Missing platform callback: ' + key)
    return {key: value for key, value in requested.items() if key in available}


def register_native(ctx, **requested):
    from gateway.platform_registry import PlatformEntry
    options = platform_options(PlatformEntry, requested)
    register = ctx.register_platform
    signature(register).bind(**options)
    if register(**options) is None:
        raise IncompatibleHermes('Platform registration declined')
