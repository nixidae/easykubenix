"""Credentials on a real cluster: what an apply writes and what a diff prints.

    rotate one     `ekn kubeapply` with one of a Secret's two variables set
                   writes that credential and leaves the other one alone
                   (nixidae/security#42)
    diff a Secret  `ekn clusterdiff` names the changed keys and prints no
                   value (nixidae/security#61)
    diff SOPS      the same for a SOPS-encrypted object that is no Secret
                   (nixidae/security#68)
    crash          an error no command catches, with the credentials
                   decrypted, prints none of them (nixidae/security#77)

A finding does not end the phase: each check reports, and the phase fails
at its end with all of them.
"""

from __future__ import annotations

import base64
import json
import shlex
from typing import Any

from kr8s.asyncio.objects import ConfigMap, Secret
from vivarium_k8s import cluster
from vivarium_runner import Machine, MachineError, Machines

INSTANCE = "/root/credentials.nix"
ENCRYPTED = "/root/encrypted.json"
# The same instance with an object of a kind the cluster does not serve.
BROKEN = "/root/broken.nix"
UNSERVED = "/root/unserved.json"
AGE_KEY = "/root/age.txt"
APPLY_TIMEOUT = 5 * 60


async def ekn(cp: Machine, settings: dict[str, Any], command: str, variables: dict[str, str]) -> str:
    """One `ekn` command on the instance, with *variables* exported. Its stdout."""
    # Any: a phase's settings are free-form JSON.
    exported = " ".join(
        f"{name}={shlex.quote(value)}" for name, value in {**variables, "SOPS_AGE_KEY_FILE": AGE_KEY}.items()
    )
    done = await cp.succeed(
        f"{exported} {settings['ekn']} {command} --file {INSTANCE} --i-dont-know-which-cluster-this-is",
        timeout=APPLY_TIMEOUT,
    )
    return done.stdout


async def encrypt(cp: Machine, settings: dict[str, Any], value: str) -> None:
    """Write the ConfigMap that holds *value* where the instance reads it, SOPS-encrypted."""
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "app", "namespace": settings["credentialsNamespace"]},
        "data": {"config": value},
    }
    await cp.succeed(f"printf %s {shlex.quote(json.dumps(manifest))} > /root/plain.json")
    await cp.succeed(
        f"sops --encrypt --age $(age-keygen -y {AGE_KEY}) --encrypted-regex '^data$'"
        f" --input-type json --output-type json /root/plain.json > {ENCRYPTED}"
    )
    await cp.fail(f"grep --quiet --fixed-strings {value} {ENCRYPTED}")


def leaks(output: str, values: list[str]) -> list[str]:
    """The *values* that *output* holds, plain or in base64."""
    return [value for value in values if value in output or base64.b64encode(value.encode()).decode() in output]


async def test(vms: Machines) -> None:
    settings = vms.settings
    cp = vms.cp
    api = await cluster(vms)
    namespace = settings["credentialsNamespace"]
    password, token = settings["passwordVariable"], settings["tokenVariable"]
    found = []

    await cp.succeed(f"age-keygen -o {AGE_KEY}")
    instance = (
        f"let c = builtins.fromJSON (builtins.readFile {settings['credentialsInstance']}); in"
        f' {{ config = c // {{ kubernetes = c.kubernetes // {{ rawFiles = [ {{ path = "{ENCRYPTED}"; }} ]; }}; }}; }}'
    )
    await cp.succeed(f"printf %s {shlex.quote(instance)} > {INSTANCE}")
    broken = instance.replace("rawFiles = [", f'rawFiles = [ {{ path = "{UNSERVED}"; }}')
    await cp.succeed(f"printf %s {shlex.quote(broken)} > {BROKEN}")
    unserved = {
        "apiVersion": "ekn.example.com/v1",
        "kind": "Unserved",
        "metadata": {"name": "x", "namespace": namespace},
    }
    await cp.succeed(f"printf %s {shlex.quote(json.dumps(unserved))} > {UNSERVED}")

    async def stored() -> dict[str, str]:
        secret = await Secret.get("login", namespace=namespace, api=api)
        return {key: base64.b64decode(value).decode() for key, value in secret.raw["data"].items()}

    await encrypt(cp, settings, "first-config")
    await ekn(cp, settings, "kubeapply", {password: "first-password", token: "first-token"})
    created = {"username": "ci", "password": "first-password", "token": "first-token"}
    if await stored() != created:
        raise MachineError(f"the first apply did not create the Secret as given: {await stored()}")
    app = await ConfigMap.get("app", namespace=namespace, api=api)
    if app.raw["data"]["config"] != "first-config":
        raise MachineError(f"the first apply did not decrypt the ConfigMap: {app.raw['data']}")

    await ekn(cp, settings, "kubeapply", {password: "second-password"})
    rotated = await stored()
    if rotated["password"] != "second-password":
        found.append(f"the rotated password is not on the cluster: {rotated['password']}")
    if rotated["token"] != "first-token":
        found.append(f"rotating the password wrote over the token: {rotated['token']}")
    print(f"[credentials] after rotating one of two: {rotated}", flush=True)

    await encrypt(cp, settings, "second-config")
    diff = await ekn(cp, settings, "clusterdiff", {password: "third-password"})
    print(f"[credentials] clusterdiff:\n{diff}", flush=True)
    found += [
        f"the diff does not name the changed {label}"
        for label in ("Secret/login", "ConfigMap/app")
        if label not in diff
    ]
    values = ["second-password", "third-password", "first-token", "first-config", "second-config"]
    found += [f"the diff prints {value}" for value in leaks(diff, values)]

    crashed = await cp.execute(
        f"{password}=fourth-password SOPS_AGE_KEY_FILE={AGE_KEY} {settings['ekn']} kubeapply --file {BROKEN}"
        " --skip-schema-check --i-dont-know-which-cluster-this-is 2>&1",
        timeout=APPLY_TIMEOUT,
    )
    print(f"[credentials] an uncaught error:\n{crashed.stdout}", flush=True)
    if crashed.returncode == 0 or "Traceback" not in crashed.stdout:
        found.append("the apply of an unserved kind raised no uncaught error, so nothing is known of what one prints")
    values = ["second-password", "fourth-password", "first-token", "second-config"]
    found += [f"an uncaught error prints {value}" for value in leaks(crashed.stdout, values)]

    if found:
        raise MachineError("\n".join(found))
