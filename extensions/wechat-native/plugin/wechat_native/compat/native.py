"""Hermes symbols used by the adapter, grouped by their actual owning module.

PEP 562 keeps imports lazy. Never save a profile, context, registry or runner in
this module: Hermes replaces several of them when the active owner changes.
Keep the original import failures visible to the adapter's fail-closed checks.
"""
from importlib import import_module


_MODULES = {
    'agent.turn_facade': ('detached_fork_origin',),
    'agent.image_routing': ('build_native_content_parts',),
    'agent.auxiliary_client': ('scoped_runtime_main',),
    'agent.prompt_builder': ('load_soul_md',),
    'agent.context_references': ('inert_references',),
    'agent.delegation_context': ('is_delegated_child_context',),
    'approval.context': ('_approval_tool_call_id',),
    'cron.cancellation': ('cancel_requested',),
    'cron.delivery_queue': ('get_status',),
    'cron.execution_identity': ('current_cron_execution', '_current_cron_execution_job'),
    'cron.executions': ('get_execution',),
    'cron.job_definition': ('JOB_DEFINITION_FIELDS',),
    'cron.jobs': ('_current_cron_store', '_wn_request_binding', '_normalize_job_record', 'get_job'),
    'cron.prompt_scan': ('_scan_cron_prompt',),
    'cron.scheduler': ('create_job_with_scheduler_registration',),
    'cron.scheduler_delivery': ('_normalize_deliver_value',),
    'gateway.config': ('Platform',),
    'gateway.media_policy': ('apply_media_policy_env',),
    'gateway.owner_identity': ('host_owner_subject', 'same_owner'),
    'gateway.platforms.base': (
        'BasePlatformAdapter',
        'MessageEvent',
        'SendResult',
        '_ExtractedResponse',
        'cache_image_from_url',
        'validate_inbound_media_size',
        'validate_media_delivery_path',
    ),
    'gateway.platforms.event': ('MessageType', 'clean_attachment_filename'),
    'gateway.profile_routing': ('ProfileRoute',),
    'gateway.run': ('_gateway_runner_ref', '_load_gateway_config'),
    'gateway.session_authorities': ('active_authority', 'authority_for_home', 'async_owner_scope', 'require_serving'),
    'gateway.session_context': (
        '_SESSION_TURN_EVENT',
        'bound_session_env',
        'bound_session_key',
        'bound_turn_origin',
        'mask_session_context',
    ),
    'gateway.session_cron': ('current_execution',),
    'gateway.session_display': ('admission_submission',),
    'gateway.session_identity': ('replace_source',),
    'gateway.session_ingress': ('admission_author', 'executing_admission', 'viewer_turn'),
    'gateway.session_policy': ('active_policy',),
    'hermes_cli': ('profiles', 'projects_db'),
    'hermes_cli.config': ('atomic_config_replace', 'read_user_config_raw', 'user_config_edit',
                          '_env_write_lock', '_write_env_lines', '_quote_env_value', 'require_env_writable'),
    'hermes_cli.dotenv_parser': ('parse_dotenv_bindings_text',),
    'hermes_cli.config_backend': (
        'CONFIG_MUTATION_LOCK',
        'ConfigBackendUnavailable',
        'ConfigVersionConflictError',
    ),
    'hermes_cli.config_defaults': ('DEFAULT_CONFIG', 'OPTIONAL_ENV_VARS'),
    'hermes_cli.config_model_section': ('_normalize_root_model_keys',),
    'hermes_cli.config_store': ('ConfigLayer', 'ConfigStore', 'OnReadError'),
    'hermes_cli.managed_scope': ('apply_managed_overlay',),
    'hermes_cli.plugin_host_http_auth': ('admitted_for_sensitive_route',),
    'hermes_cli.plugin_identity': ('installed_trees',),
    'hermes_cli.plugin_session': ('fork_origin', 'in_delegated_child'),
    'hermes_cli.plugins_activation': ('reload_running_gateway',),
    'hermes_cli.profile_env': ('load_env_file',),
    'hermes_cli.profile_model_seed': ('launch_model_seed',),
    'hermes_cli.profiles_initialization': ('clone_staging_dir', 'finish_profile_layout', 'publish_staging'),
    'hermes_cli.default_plugins': ('installer_lock',),
    'hermes_cli.web_server_sessions': ('_open_session_db_for_profile',),
    'persistence.authority.runtime': ('parse_mutation',),
    'persistence.core.errors': ('PersistenceError',),
    'hermes_constants': (
        'get_default_hermes_root',
        'get_hermes_dir',
        'get_hermes_home',
        'get_process_hermes_home',
        'hermes_home_key',
    ),
    'tools.mcp.handlers': ('_adopter_identity_digest',),
    'tools.mcp.models': ('_mcp_registry_scope', '_resolve_server_key', 'get_runtime_store'),
    'tools.mcp.transport': ('_interpolate_env_vars',),
    'tools.registry': ('registry',),
    'tools.toolsets': (
        'BUILTIN_TOOLSET_NAMES',
        'BUILTIN_TOOL_NAMES',
        '_LEGACY_TOOLSET_MAP',
        '_get_platform_tools',
        'enabled_mcp_server_names',
        'resolve_toolset',
    ),
}
_ORIGIN = {symbol: module for module, symbols in _MODULES.items() for symbol in symbols}
if len(_ORIGIN) != sum(map(len, _MODULES.values())):
    raise RuntimeError('Ambiguous Hermes symbol')


def __getattr__(name):
    module = _ORIGIN.get(name)
    if module is None:
        raise AttributeError(name)
    if module == 'hermes_cli':
        return import_module(f'hermes_cli.{name}')
    return getattr(import_module(module), name)


def __dir__():
    return sorted(set(globals()).union(_ORIGIN))


def report_cron_failure(execution_id, reason):
    record = getattr(import_module('cron.jobs'), '_wn_send_failed', None)
    if record:
        record(execution_id, reason)


def steer_ticket(images, live):
    return import_module('agent.interrupt_control').WeChatSteer(images, live)
