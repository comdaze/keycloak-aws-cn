#!/usr/bin/env python3
"""password grant 取 alice/bob token, 打印 claims (不验签, 不打印 token), 并检查 discovery/JWKS。"""
import base64, json, os, subprocess, urllib.parse, urllib.request
R = os.environ.get("REGION", "cn-northwest-1"); S = os.environ.get("STACK", "keycloak-cn")
def aws(*a): return subprocess.run(["aws", *a, "--region", R], capture_output=True, text=True, check=True).stdout.strip()
def ssm(n): return aws("ssm", "get-parameter", "--name", n, "--with-decryption", "--query", "Parameter.Value", "--output", "text")
iss = aws("cloudformation", "describe-stacks", "--stack-name", S, "--query", "Stacks[0].Outputs[?OutputKey=='IssuerUrl'].OutputValue", "--output", "text")
def get(u, data=None):
    with urllib.request.urlopen(urllib.request.Request(u, data=data), timeout=60) as r: return json.load(r)
disc = get(iss + "/.well-known/openid-configuration")
print("discovery issuer:", disc["issuer"], "| match:", disc["issuer"] == iss)
print("jwks_uri:", disc["jwks_uri"], "| keys:", len(get(disc["jwks_uri"])["keys"]))
sec = ssm("keycloak-cn-agent-app-secret")
for u in ("alice", "bob"):
    f = urllib.parse.urlencode({"grant_type": "password", "client_id": "agent-app", "client_secret": sec,
                                "username": u, "password": ssm("keycloak-cn-user-" + u)}).encode()
    t = get(disc["token_endpoint"], f)["access_token"].split(".")[1]
    c = json.loads(base64.urlsafe_b64decode(t + "=" * (-len(t) % 4)))
    print(u, {k: c.get(k) for k in ("iss", "aud", "azp", "sub", "exp")}, "lifetime:", c["exp"] - c["iat"])
