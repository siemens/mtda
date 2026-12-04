# ---------------------------------------------------------------------------
# agent commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click

from mtda.cli.errors import CliError, MtdaGroup
from mtda.cli.options import pass_context
from mtda.cli.output import aligned, format_uptime
from mtda.config import SOURCE
import mtda.constants as CONSTS

CONFIG_SOURCES = {
    SOURCE.DEFAULTS: 'default locations',
    SOURCE.ENVIRONMENT: '$MTDA_CONFIG',
    SOURCE.EXPLICIT: 'command line',
}


@click.group('agent', cls=MtdaGroup)
def agent_group():
    """Inspect the agent."""


def component_label(component):
    """Name of a component as in the configuration: <kind> for subsystems
    without instances, <kind>.<name> for the others."""
    kind, name = component['kind'], component['name']
    if name is None:
        return kind
    if name in (CONSTS.DEFAULT_INSTANCE, kind):
        name = CONSTS.DEFAULT_INSTANCE
    return f'{kind}.{name}'


def _uptime(seconds):
    if seconds is None:
        return '-'
    return format_uptime(seconds) or '0 seconds'


def _os_text(os_release):
    parts = [os_release.get('NAME'), os_release.get('VERSION_ID')]
    if os_release.get('VERSION_CODENAME'):
        parts.append(f"({os_release['VERSION_CODENAME']})")
    full = os_release.get('DEBIAN_VERSION_FULL')
    if full != os_release.get('VERSION_ID'):
        parts.append(full)
    return ' '.join(p for p in parts if p)


def _interface_rows(interfaces):
    name_width = max(len(i['name']) for i in interfaces)
    mac_width = max(len(i['mac'] or '-') for i in interfaces)
    return [f"{i['name']:<{name_width}}  {i['mac'] or '-':<{mac_width}}  "
            f"{', '.join(i['addresses']) or '-'}" for i in interfaces]


def system_lines(info):
    """Lines describing the system information of the agent host (as
    returned by agent_system())."""
    def value(v):
        return '-' if v is None or v == '' else v

    os_release = info['os_release'] or {}
    variant = ' '.join(v for v in (os_release.get('VARIANT'),
                                   os_release.get('VARIANT_VERSION')) if v)
    kernel = value(info['kernel'])
    if info['arch']:
        kernel = f"{kernel} ({info['arch']})"
    fields = [('hostname', value(info['hostname'])),
              ('machine-id', value(info['machine_id'])),
              ('os', value(_os_text(os_release)))]
    if variant:
        fields.append(('variant', variant))
    if os_release.get('BUILD_ID'):
        fields.append(('build', os_release['BUILD_ID']))
    fields += [('kernel', kernel),
               ('mtda', value(info['version'])),
               ('uptime', _uptime(info['uptime'])),
               ('agent uptime', _uptime(info['agent_uptime']))]
    interfaces = info['interfaces'] or []
    rows = _interface_rows(interfaces) if interfaces else ['-']
    fields.append(('interfaces', rows[0]))
    width = len('agent uptime') + 1
    lines = aligned(fields, width=width)
    lines += [f"{'':<{width + 2}}{row}" for row in rows[1:]]
    return lines


@agent_group.command('status', json_output=True)
@click.option('-s', '--system', is_flag=True,
              help='Print the system information of the agent host instead '
                   'of its drivers')
@pass_context
def agent_status(ctx, system):
    """Print the drivers of the agent and their state (or with --system the
    system information of the agent host)."""
    if system:
        ctx.output.record(ctx.client.agent_system(), system_lines)
        return 0
    rows = [{'component': component_label(c), 'kind': c['kind'],
             'name': c['name'], 'driver': c['driver'], 'state': c['state']}
            for c in ctx.client.agent_status()]
    ctx.output.table([('component', 'COMPONENT'), ('driver', 'DRIVER'),
                      ('state', 'STATE')], rows)
    return 0


@agent_group.command('discover', json_output=True)
@click.option('-t', '--timeout', type=click.FloatRange(min=0), default=2.0,
              show_default=True, metavar='SECONDS',
              help='How long to wait for agents to announce themselves')
@pass_context
def agent_discover(ctx, timeout):
    """List the agents found on the local network (ZeroConf)."""
    from mtda.discovery import Watcher
    agents = Watcher(CONSTS.MDNS.TYPE).discover(timeout)
    if not agents and not ctx.output.json:
        ctx.output.message('no agent found')
    ctx.output.table([('name', 'NAME'), ('address', 'ADDRESS'),
                      ('port', 'PORT')], agents)
    return 0


def config_header(where, config):
    """Comments naming the configuration files that were read (in
    increasing order of precedence) and those that were not."""
    source = CONFIG_SOURCES.get(config['source'], config['source'])
    lines = [f'# mtda configuration of the {where}',
             f'# files from {source}, later ones take precedence:']
    for path, read in config['files']:
        lines.append(f"#   {'read' if read else 'not read':<9}{path}")
    if not any(read for _, read in config['files']):
        lines.append('# no configuration file could be read')
    return '\n'.join(lines) + '\n#'


@agent_group.command('config')
@click.option('-s', '--skip-header', is_flag=True,
              help='Do not print the header naming the configuration files')
@pass_context
def agent_config(ctx, skip_header):
    """Print the configuration of the agent."""
    client = ctx.client
    config = client.config_get()
    if config is None:
        raise CliError('the agent did not load its configuration from files')
    if not skip_header:
        where = f'agent {client.remote()}:{client.ctrlport()}'
        if client.ssh_host():
            where += f' via ssh {client.ssh_host()}'
        ctx.output.text(config_header(where, config))
    content = config['content'].rstrip('\n')
    if content:
        ctx.output.text(content)
    return 0
