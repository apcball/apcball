from .sql import uninstall_sql


def uninstall_hook(env):
    env.cr.execute(uninstall_sql())
