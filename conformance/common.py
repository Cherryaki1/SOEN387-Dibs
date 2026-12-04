"""Conformance harness (Chapter 2, Listing 2.14).

It reads the CONTRACT, calls the LIVE service, and validates what comes back.
It never imports the service's code: it would judge an implementation in any
language exactly as it judges this one. Every response is checked twice:
its status must be documented for that operation, and its body must match the
schema the contract gives for that status.
"""

import argparse
import json
import os
import sys
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

import yaml
from jsonschema import Draft202012Validator


class CheckFailed(AssertionError):
    pass


class Suite:
    def __init__(self, name, contract_path):
        parser = argparse.ArgumentParser(description=name)
        parser.add_argument("--base", default=os.environ.get("DIBS_API", "http://localhost:8000"))
        parser.add_argument("--idp", default=os.environ.get("DIBS_IDP", "http://localhost:8080"))
        parser.add_argument("--provider", default=os.environ.get("DIBS_PROVIDER", "http://localhost:8090"))
        parser.add_argument("--garage", default="grg_conf")
        parser.add_argument("--contract", default=contract_path)
        self.args = parser.parse_args()
        with open(self.args.contract, encoding="utf-8") as f:
            self.spec = yaml.safe_load(f)
        self.name = name
        self.base = self.args.base.rstrip("/")
        self.garage = self.args.garage
        self.results = []
        self._tokens = {}

    # -- the contract ---------------------------------------------------------------------

    def _resolve(self, node):
        while isinstance(node, dict) and "$ref" in node and len(node) == 1:
            target = self.spec
            for part in node["$ref"].lstrip("#/").split("/"):
                target = target[part]
            node = target
        return node

    def schema_for(self, path, method, status):
        operation = self.spec["paths"][path][method]
        responses = operation["responses"]
        if str(status) not in responses:
            raise CheckFailed(f"{method.upper()} {path} returned {status}, which the contract does not document")
        response = self._resolve(responses[str(status)])
        schema = response["content"]["application/json"]["schema"]
        # Carry the components along so that $ref: '#/components/...' resolves.
        return {**schema, "components": self.spec["components"]}

    def conforms(self, path, method, response):
        status, body = response
        errors = sorted(Draft202012Validator(self.schema_for(path, method, status)).iter_errors(body),
                        key=lambda e: list(e.path))
        if errors:
            where = "/".join(str(p) for p in errors[0].path) or "body"
            raise CheckFailed(f"{method.upper()} {path} {status}: {where}: {errors[0].message}")
        return body

    # -- the wire ---------------------------------------------------------------------------

    def call(self, method, path, token=None, body=None, headers=None, base=None):
        url = (base or self.base) + path
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        request = urllib.request.Request(url, data=data, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as res:
                raw, status, self.last_headers = res.read(), res.status, dict(res.headers)
        except urllib.error.HTTPError as err:
            raw, status, self.last_headers = err.read(), err.code, dict(err.headers)
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, raw.decode(errors="replace")

    def token(self, role, garage=None):
        garage = garage or self.garage
        if (role, garage) not in self._tokens:
            query = urllib.parse.urlencode({"role": role, "garage": garage, "client": "conformance"})
            with urllib.request.urlopen(f"{self.args.idp.rstrip('/')}/token?{query}", timeout=10) as res:
                self._tokens[(role, garage)] = json.load(res)["token"]
        return self._tokens[(role, garage)]

    @staticmethod
    def key():
        return "conf-" + uuid.uuid4().hex

    # -- running -----------------------------------------------------------------------------

    def check(self, description):
        def register(fn):
            try:
                fn()
                self.results.append((True, description, None))
            except CheckFailed as err:
                self.results.append((False, description, str(err)))
            except Exception as err:  # a crash in a check is a failed check, with its reason
                self.results.append((False, description, f"{type(err).__name__}: {err}\n"
                                                          f"{traceback.format_exc(limit=2)}"))
            return fn
        return register

    def report(self):
        print(f"Conformance run against {self.base} (contract {self.spec['info']['version']}: "
              f"{os.path.basename(self.args.contract)})")
        for ok, description, reason in self.results:
            print(f"  {'PASS' if ok else 'FAIL'} {description}")
            if reason:
                print("         " + reason.replace("\n", "\n         "))
        passed = sum(ok for ok, _, _ in self.results)
        print(f"\n{passed}/{len(self.results)} passed")
        sys.exit(0 if passed == len(self.results) else 1)


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)
