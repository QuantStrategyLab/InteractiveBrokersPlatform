"""Gateway discovery, connection settings and limit price configuration."""

import json
import os

try:
    from quant_platform_kit.cloud import get_compute_discovery
except ImportError:
    get_compute_discovery = None


class IBKRGatewayUnavailableError(ConnectionError):
    """Raised after retryable IBKR gateway connection attempts are exhausted."""


def get_project_id():
    try:
        from quant_platform_kit.cloud import get_deployment_context
        return get_deployment_context().project_id
    except Exception:
        return os.getenv('GOOGLE_CLOUD_PROJECT')


def get_ib_gateway_ip_mode(main):
    raw_value = main.os.getenv('IB_GATEWAY_IP_MODE')
    if raw_value is None and hasattr(main, 'RUNTIME_SETTINGS'):
        raw_value = main.RUNTIME_SETTINGS.ib_gateway_ip_mode
    return main.resolve_ib_gateway_ip_mode(raw_value, logger=lambda message: print(message, flush=True))


def resolve_gce_instance_ip(main, instance_name, zone):
    gateway_project = getattr(main.RUNTIME_SETTINGS, 'ib_gateway_project_id', None)
    if not main.get_compute_discovery:
        if gateway_project:
            raise main.IBKRGatewayUnavailableError(f'GCE Gateway discovery unavailable for configured project {gateway_project}')
        print(f'quant_platform_kit.cloud not installed, using {instance_name} as host directly', flush=True)
        return instance_name
    try:
        ip_mode = main.get_ib_gateway_ip_mode()
        project = gateway_project or main.get_project_id()
        host = main.get_compute_discovery().resolve_instance_ip(instance_name, zone, project_id=project, prefer_internal=ip_mode == 'internal')
        if gateway_project and (not host or host == instance_name):
            raise ValueError('GCE Gateway discovery returned no address')
        return host
    except Exception as exc:
        if gateway_project:
            raise main.IBKRGatewayUnavailableError(f'GCE Gateway address unavailable in configured project {gateway_project}') from None
        print(f'GCE resolve failed for {instance_name}: {exc}, using as hostname', flush=True)
    return instance_name


def get_ib_host(main):
    if main.IB_HOST:
        return main.IB_HOST
    host = main.RUNTIME_SETTINGS.ib_gateway_instance_name
    zone = main.RUNTIME_SETTINGS.ib_gateway_zone
    if getattr(main.RUNTIME_SETTINGS, 'ib_gateway_project_id', None) and (not zone):
        raise main.IBKRGatewayUnavailableError('GCE Gateway zone is required when a Gateway project is configured')
    if zone:
        host = main.resolve_gce_instance_ip(host, zone)
    main._publish_ib_host(host)
    return host


def get_ib_connect_timeout_seconds():
    raw_value = os.getenv('IBKR_CONNECT_TIMEOUT_SECONDS', '60')
    try:
        timeout_seconds = int(raw_value)
    except (TypeError, ValueError):
        print(f'Invalid IBKR_CONNECT_TIMEOUT_SECONDS={raw_value!r}; using 60', flush=True)
        return 60
    if timeout_seconds <= 0:
        print(f'Invalid IBKR_CONNECT_TIMEOUT_SECONDS={raw_value!r}; using 60', flush=True)
        return 60
    return timeout_seconds


DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL = {'SOXL': 1.015, 'TQQQ': 1.01}
LIMIT_PREMIUM_ENV = ('IBKR_LIMIT_BUY_PREMIUM_BY_SYMBOL_JSON', 'LIMIT_BUY_PREMIUM_BY_SYMBOL_JSON')


def _load_limit_buy_premium_by_symbol(*env_names: str) -> dict[str, float]:
    raw_value = ''
    for env_name in env_names:
        value = os.getenv(env_name)
        if value and value.strip():
            raw_value = value.strip()
            break
    if not raw_value:
        return dict(DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL)
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise ValueError(f'Invalid limit buy premium map JSON: {raw_value!r}') from exc
    if not isinstance(payload, dict):
        raise ValueError('Limit buy premium map must be a JSON object keyed by symbol.')
    parsed: dict[str, float] = {}
    for symbol, premium in payload.items():
        symbol_text = str(symbol or '').strip().upper()
        if not symbol_text:
            continue
        premium_value = float(premium)
        if premium_value <= 0.0:
            raise ValueError(f'Limit buy premium for {symbol_text} must be positive.')
        parsed[symbol_text] = premium_value
    return parsed
