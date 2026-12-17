"""Field schemas for "Automation Testing by Self" Step 2 — Dynamic Application Configuration.

One schema per AutomationWorkspace.PROJECT_TYPES code ('Website' and 'WebApp' share the same
schema, matching the spec's "Website / Web Application" grouping). 'Specialized' additionally
carries a sub-type selector with its own nested schema per sub-type.

Each field: {name, label, type, choices?, help?}. type is one of: text/url/password/select/checkbox.
A 'password' type is the signal to encrypt that value (see crypto.py) and never echo it back.
"""

_WEB_FIELDS = [
    {'name': 'app_url', 'label': 'Application URL', 'type': 'url'},
    {'name': 'login_required', 'label': 'Login Required', 'type': 'checkbox'},
    {'name': 'auth_type', 'label': 'Authentication Type', 'type': 'select',
     'choices': ['Form Login', 'Basic Auth', 'SSO', 'OAuth', 'Token']},
    {'name': 'username', 'label': 'Username', 'type': 'text'},
    {'name': 'password', 'label': 'Password', 'type': 'password'},
    {'name': 'browser', 'label': 'Browser', 'type': 'select', 'choices': ['Chrome', 'Firefox', 'Edge', 'Safari']},
    {'name': 'browser_version', 'label': 'Browser Version', 'type': 'select', 'choices': ['Auto Detect', 'Specific']},
    {'name': 'start_page', 'label': 'Start Page', 'type': 'text'},
    {'name': 'test_account_role', 'label': 'Test Account / User Role', 'type': 'text'},
    {'name': 'viewport', 'label': 'Viewport', 'type': 'select', 'choices': ['Desktop', 'Tablet', 'Mobile']},
    {'name': 'headless', 'label': 'Headless Mode', 'type': 'checkbox'},
    {'name': 'ssl_handling', 'label': 'SSL Certificate Handling', 'type': 'select', 'choices': ['Validate', 'Ignore']},
    {'name': 'proxy', 'label': 'Proxy Configuration', 'type': 'text'},
    {'name': 'cookie_config', 'label': 'Cookie / Session Configuration', 'type': 'text'},
]

_MOBILE_FIELDS = [
    {'name': 'app_name', 'label': 'Application Name', 'type': 'text'},
    {'name': 'platform', 'label': 'Platform', 'type': 'select', 'choices': ['Android', 'iOS']},
    {'name': 'build_type', 'label': 'Application Build', 'type': 'select', 'choices': ['APK', 'AAB', 'IPA']},
    {'name': 'package_name', 'label': 'Application Package Name', 'type': 'text'},
    {'name': 'bundle_id', 'label': 'Bundle Identifier', 'type': 'text'},
    {'name': 'device_type', 'label': 'Device Type', 'type': 'select', 'choices': ['Real Device', 'Emulator', 'Simulator']},
    {'name': 'device_name', 'label': 'Device Name', 'type': 'text'},
    {'name': 'device_udid', 'label': 'Device UDID', 'type': 'text'},
    {'name': 'os_version', 'label': 'Operating System Version', 'type': 'text'},
    {'name': 'appium_server_url', 'label': 'Appium Server URL', 'type': 'url'},
    {'name': 'automation_driver', 'label': 'Automation Driver', 'type': 'select', 'choices': ['UiAutomator2', 'XCUITest']},
    {'name': 'launch_activity', 'label': 'Launch Activity (Android)', 'type': 'text'},
    {'name': 'login_required', 'label': 'Login Required', 'type': 'checkbox'},
    {'name': 'username', 'label': 'Username', 'type': 'text'},
    {'name': 'password', 'label': 'Password', 'type': 'password'},
    {'name': 'install_strategy', 'label': 'App Installation Strategy', 'type': 'select',
     'choices': ['Reinstall every run', 'Install if missing', 'Never reinstall']},
    {'name': 'reset_before_execution', 'label': 'Reset Application Before Execution', 'type': 'checkbox'},
    {'name': 'orientation', 'label': 'Orientation', 'type': 'select', 'choices': ['Portrait', 'Landscape']},
    {'name': 'permissions', 'label': 'Permissions', 'type': 'text'},
    {'name': 'network_config', 'label': 'Network Configuration', 'type': 'text'},
]

_DESKTOP_FIELDS = [
    {'name': 'app_name', 'label': 'Application Name', 'type': 'text'},
    {'name': 'os', 'label': 'Operating System', 'type': 'select', 'choices': ['Windows', 'macOS', 'Linux']},
    {'name': 'app_type', 'label': 'Application Type', 'type': 'select', 'choices': ['Installed', 'Portable']},
    {'name': 'executable_path', 'label': 'Executable Path', 'type': 'text'},
    {'name': 'launch_args', 'label': 'Application Launch Arguments', 'type': 'text'},
    {'name': 'working_dir', 'label': 'Working Directory', 'type': 'text'},
    {'name': 'execution_machine', 'label': 'Execution Machine', 'type': 'text'},
    {'name': 'os_version', 'label': 'OS Version', 'type': 'text'},
    {'name': 'login_required', 'label': 'Login Required', 'type': 'checkbox'},
    {'name': 'username', 'label': 'Username', 'type': 'text'},
    {'name': 'password', 'label': 'Password', 'type': 'password'},
    {'name': 'window_mode', 'label': 'Window Mode', 'type': 'select', 'choices': ['Normal', 'Maximized']},
    {'name': 'display_resolution', 'label': 'Display Resolution', 'type': 'text'},
    {'name': 'admin_privileges', 'label': 'Admin Privileges Required', 'type': 'checkbox'},
]

_API_FIELDS = [
    {'name': 'api_name', 'label': 'API Name', 'type': 'text'},
    {'name': 'base_url', 'label': 'Base URL', 'type': 'url'},
    {'name': 'api_spec', 'label': 'API Specification', 'type': 'select', 'choices': ['Swagger', 'OpenAPI']},
    {'name': 'api_type', 'label': 'API Type', 'type': 'select', 'choices': ['REST', 'SOAP', 'GraphQL', 'gRPC']},
    {'name': 'auth_type', 'label': 'Authentication Type', 'type': 'select',
     'choices': ['Bearer', 'Basic', 'OAuth2', 'API Key']},
    {'name': 'client_id', 'label': 'Client ID', 'type': 'text'},
    {'name': 'client_secret', 'label': 'Client Secret', 'type': 'password'},
    {'name': 'access_token', 'label': 'Access Token', 'type': 'password'},
    {'name': 'proxy', 'label': 'Proxy Configuration', 'type': 'text'},
    {'name': 'ssl_config', 'label': 'SSL Configuration', 'type': 'select', 'choices': ['Validate', 'Ignore']},
    {'name': 'default_headers', 'label': 'Default Headers', 'type': 'text'},
    {'name': 'timeout', 'label': 'Timeout (seconds)', 'type': 'text'},
]

_PWA_FIELDS = [
    {'name': 'app_url', 'label': 'Application URL', 'type': 'url'},
    {'name': 'browser', 'label': 'Browser', 'type': 'select', 'choices': ['Chrome', 'Firefox', 'Edge', 'Safari']},
    {'name': 'platform', 'label': 'Platform', 'type': 'select', 'choices': ['Desktop', 'Mobile']},
    {'name': 'install_mode', 'label': 'Installation Mode', 'type': 'select', 'choices': ['Browser', 'Installed PWA']},
    {'name': 'login_required', 'label': 'Login Required', 'type': 'checkbox'},
    {'name': 'username', 'label': 'Username', 'type': 'text'},
    {'name': 'password', 'label': 'Password', 'type': 'password'},
    {'name': 'offline_testing', 'label': 'Offline Testing', 'type': 'checkbox'},
    {'name': 'service_worker_testing', 'label': 'Service Worker Testing', 'type': 'checkbox'},
    {'name': 'viewport', 'label': 'Device / Viewport', 'type': 'select', 'choices': ['Desktop', 'Tablet', 'Mobile']},
]

_EMBEDDED_FIELDS = [
    {'name': 'device_name', 'label': 'Device Name', 'type': 'text'},
    {'name': 'device_type', 'label': 'Device Type', 'type': 'select', 'choices': ['Sensor', 'Controller', 'Embedded Device']},
    {'name': 'hardware_model', 'label': 'Hardware Model', 'type': 'text'},
    {'name': 'firmware_version', 'label': 'Firmware Version', 'type': 'text'},
    {'name': 'connection_type', 'label': 'Connection Type', 'type': 'select', 'choices': ['USB', 'Serial', 'TCP', 'MQTT']},
    {'name': 'device_ip', 'label': 'Device IP', 'type': 'text'},
    {'name': 'port', 'label': 'Port', 'type': 'text'},
    {'name': 'protocol', 'label': 'Communication Protocol', 'type': 'text'},
    {'name': 'authentication', 'label': 'Authentication', 'type': 'password'},
    {'name': 'test_environment', 'label': 'Test Environment', 'type': 'select', 'choices': ['Hardware', 'Simulator']},
]

SPECIALIZED_SUBTYPES = [
    ('SmartTV', 'Smart TV'), ('Wearable', 'Wearable'), ('VRAR', 'VR / AR'),
    ('Kiosk', 'Kiosk / POS'), ('Games', 'Games'),
]

_SPECIALIZED_SUB_FIELDS = {
    'SmartTV': [
        {'name': 'tv_os', 'label': 'TV OS', 'type': 'text'},
        {'name': 'device_model', 'label': 'Device Model', 'type': 'text'},
        {'name': 'app_package', 'label': 'Application Package', 'type': 'text'},
        {'name': 'remote_control_connection', 'label': 'Remote Control Connection', 'type': 'text'},
    ],
    'Wearable': [
        {'name': 'watch_os', 'label': 'Watch OS', 'type': 'text'},
        {'name': 'device_model', 'label': 'Device Model', 'type': 'text'},
        {'name': 'paired_mobile_device', 'label': 'Paired Mobile Device', 'type': 'text'},
        {'name': 'app_build', 'label': 'Application Build', 'type': 'text'},
    ],
    'VRAR': [
        {'name': 'headset_model', 'label': 'Headset Model', 'type': 'text'},
        {'name': 'runtime', 'label': 'Runtime', 'type': 'text'},
        {'name': 'app_build', 'label': 'Application Build', 'type': 'text'},
        {'name': 'controller_config', 'label': 'Controller Configuration', 'type': 'text'},
    ],
    'Kiosk': [
        {'name': 'device_model', 'label': 'Device Model', 'type': 'text'},
        {'name': 'os', 'label': 'Operating System', 'type': 'text'},
        {'name': 'app_path', 'label': 'Application Path', 'type': 'text'},
        {'name': 'touch_display', 'label': 'Touch Display', 'type': 'checkbox'},
        {'name': 'peripheral_config', 'label': 'Peripheral Configuration', 'type': 'text'},
    ],
    'Games': [
        {'name': 'game_engine', 'label': 'Game Engine', 'type': 'text'},
        {'name': 'app_build', 'label': 'Application Build', 'type': 'text'},
        {'name': 'target_platform', 'label': 'Target Platform', 'type': 'text'},
        {'name': 'input_controls', 'label': 'Input Controls', 'type': 'text'},
    ],
}

FIELD_SCHEMAS = {
    'Website': _WEB_FIELDS, 'WebApp': _WEB_FIELDS, 'Mobile': _MOBILE_FIELDS, 'Desktop': _DESKTOP_FIELDS,
    'API': _API_FIELDS, 'PWA': _PWA_FIELDS, 'Embedded': _EMBEDDED_FIELDS,
}


def specialized_fields(subtype):
    return _SPECIALIZED_SUB_FIELDS.get(subtype, [])


def schema_for(project_type):
    """Fields for a non-Specialized type, or the subtype-selector-only list for Specialized
    (its real fields come from specialized_fields() once a sub-type is chosen)."""
    return FIELD_SCHEMAS.get(project_type, [])
