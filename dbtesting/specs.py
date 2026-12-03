"""What the connection form asks for, per database. The popup renders itself from these specs and the server only
keeps the keys a spec declares. Standard keys (host, port, database, username, password) go to their own columns,
everything named opt_* goes into DbConnection.options."""


def F(name, label, kind='text', col=12, **kw):
    return dict(name=name, label=label, kind=kind, col=col, **kw)


HOST = lambda: F('host', 'Host', col=9, required=True, placeholder='db.company.com or 10.0.0.5')
PORT = lambda: F('port', 'Port', 'number', col=3)
USER = lambda: F('username', 'Username', col=6)
PASS = lambda: F('password', 'Password', 'password', col=6)
SAVE_PW = lambda: F('opt_save_password', 'Save password', 'checkbox', default=True)
ACCESS = lambda: F('opt_access', 'Access', 'select', col=6, options=[['read_write', 'Read & Write'], ['read_only', 'Read only']])

_SSL_MODES = [['prefer', 'prefer'], ['disable', 'disable'], ['require', 'require']]


def _basic(db_label, extra_auth=(), extra_net=(), database_required=False):
    return {'tabs': [{'key': 'basic', 'label': 'Basic', 'fields': [
        HOST(), PORT(), F('database', db_label, required=database_required), *extra_net]}],
        'auth': [USER(), PASS(), *extra_auth, ACCESS(), SAVE_PW()]}


SPECS = {
    'oracle': {
        'tabs': [
            {'key': 'basic', 'label': 'Basic', 'fields': [
                HOST(), PORT(),
                F('database', 'Database', required=True,
                  prefix_select={'name': 'opt_mode', 'options': [['service', 'Service Name'], ['sid', 'SID']]},
                  help='The Service Name (or SID) of the database, e.g. ACS_HMS.PSW.GOV.PK')]},
            {'key': 'tns', 'label': 'TNS', 'fields': [
                F('opt_tns_alias', 'TNS alias', required=True, placeholder='name from tnsnames.ora'),
                F('opt_tns_dir', 'Folder of tnsnames.ora (optional)', placeholder='C:\\oracle\\network\\admin')]},
            {'key': 'custom', 'label': 'Custom', 'fields': [
                F('opt_dsn', 'Connect string', required=True,
                  placeholder='host:1521/SERVICE   or   (DESCRIPTION=(ADDRESS=...)(CONNECT_DATA=...))')]},
        ],
        'auth': [USER(), PASS(),
                 F('opt_role', 'Role', 'select', col=6, options=[['normal', 'Normal'], ['sysdba', 'SYSDBA'],
                                                                 ['sysoper', 'SYSOPER']]),
                 ACCESS(), SAVE_PW()],
    },
    'mysql': _basic('Database', extra_net=[F('opt_ssl', 'Use SSL', 'checkbox')]),
    'mariadb': _basic('Database', extra_net=[F('opt_ssl', 'Use SSL', 'checkbox')]),
    'postgresql': _basic('Database', extra_net=[
        F('opt_sslmode', 'SSL mode', 'select', col=4, options=_SSL_MODES)]),
    'sqlserver': _basic('Database', extra_net=[
        F('opt_instance', 'Instance name (optional)', col=6, placeholder='SQLEXPRESS (leave the port empty)')]),
    'sqlite': {'tabs': [{'key': 'basic', 'label': 'Basic', 'fields': [
        F('database', 'Database file path', required=True, placeholder='D:\\data\\app.db')]}], 'auth': [ACCESS()]},
    'h2': {'tabs': [{'key': 'basic', 'label': 'Basic', 'fields': [
        F('database', 'Database file path', required=True)]}], 'auth': [USER(), PASS(), ACCESS(), SAVE_PW()]},
}

DEFAULT_SPEC = None   # filled lazily per type from DB_TYPES (host/port/database/user/password)


def spec_for(db_type, db_label):
    if db_type in SPECS:
        return SPECS[db_type]
    return _basic(db_label)


def option_names(spec):
    names = {'opt_conn_type'} if len(spec['tabs']) > 1 else set()
    for tab in spec['tabs']:
        for f in tab['fields']:
            names.add(f['name'])
            if f.get('prefix_select'):
                names.add(f['prefix_select']['name'])
    names.update(f['name'] for f in spec['auth'])
    return {n for n in names if n.startswith('opt_')}
