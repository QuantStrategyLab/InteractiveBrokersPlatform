"""Register the pilot endpoints allowed by the current service binding."""

import os


def register_pilot_routes(main):
    if os.environ.get("IBKR_V2_PILOT_SERVICE_NAME"):
        from interactive_brokers_platform.application.v2_pilot_fuse import handle_pilot_fuse
        from interactive_brokers_platform.application.v2_pilot_wiring_config import caller_subjects

        caller_subjects(os.environ)
        main.app.post("/v2-pilot-fuse")(handle_pilot_fuse)

    if os.environ.get("IBKR_V2_PILOT_OBSERVE_ENABLED") == "true":
        from interactive_brokers_platform.entrypoints.v2_pilot_observe_route import register_observe_route

        register_observe_route(main)

    if os.environ.get("IBKR_V2_PILOT_SERVICE_NAME"):
        from interactive_brokers_platform.entrypoints.v2_pilot_execute_route import register_execute_route
        from interactive_brokers_platform.entrypoints.v2_pilot_reauthorize_route import register_reauthorize_route
        from interactive_brokers_platform.entrypoints.v2_pilot_register_route import register_registration_route
        from interactive_brokers_platform.entrypoints.v2_pilot_status_route import register_status_route

        register_execute_route(main)
        register_reauthorize_route(main)
        register_registration_route(main)
        register_status_route(main)
