"""Non-interactive SSH commands for a configured remote principal."""

import re
import shlex


def validate_host(host):
    if not isinstance(host, str) or not re.fullmatch(r'(?:[a-zA-Z0-9_][\w.-]*@)?[a-zA-Z0-9_][\w.-]*', host, re.ASCII):
        raise ValueError('Enter an SSH host name or user@host. Set a custom port in your SSH config.')


def ssh(host, *command):
    validate_host(host)
    # No PTY, prompts, forwarded credentials or forwarding rules from a host alias.
    return ['ssh', '-T', '-S', 'none', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes',
            '-oClearAllForwardings=yes', '-oForwardAgent=no', '-oForwardX11=no',
            '-oConnectTimeout=8', '-oServerAliveInterval=5', '-oServerAliveCountMax=2',
            '--', host, shlex.join(command)]
