#!/usr/bin/env python3
"""幂等初始化 Keycloak: realm agents / client agent-app / audience mapper / 用户 alice,bob。
只用标准库 + aws CLI (读写 SSM), 不打印任何密码或 token。
环境变量: STACK(默认 keycloak-cn) REGION(默认 cn-northwest-1) KC_URL(默认取栈输出 KeycloakUrl)
"""
import json, os, secrets, string, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

STACK = os.environ.get("STACK", "keycloak-cn")
REGION = os.environ.get("REGION", "cn-northwest-1")
REALM = "agents"
CLIENT_ID = "agent-app"
AUDIENCE = "memory-api"
P_ADMIN = "keycloak-cn-admin-password"
P_SECRET = "keycloak-cn-agent-app-secret"
USERS = {"alice": "keycloak-cn-user-alice", "bob": "keycloak-cn-user-bob"}


def aws(*args, stdin=None):
    r = subprocess.run(["aws", *args, "--region", REGION], input=stdin, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"aws {args[0]} {args[1]} failed: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def ssm_get(name):
    try:
        return aws("ssm", "get-parameter", "--name", name, "--with-decryption",
                   "--query", "Parameter.Value", "--output", "text")
    except RuntimeError as e:
        if "ParameterNotFound" in str(e):
            return None
        raise


def ssm_put(name, value):
    fd, path = tempfile.mkstemp()  # 0600; 避免密码出现在命令行
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"Name": name, "Type": "SecureString", "Value": value, "Overwrite": True}, f)
        aws("ssm", "put-parameter", "--cli-input-json", "file://" + path)
    finally:
        os.unlink(path)


def rand_pw(n=24):
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))


BASE = os.environ.get("KC_URL") or aws(
    "cloudformation", "describe-stacks", "--stack-name", STACK,
    "--query", "Stacks[0].Outputs[?OutputKey=='KeycloakUrl'].OutputValue", "--output", "text")
BASE = BASE.rstrip("/")


IS_HTTP = BASE.startswith("http://")
# shortcut: HTTP 测试模式下 Keycloak 把公网来源视为 external 并要求 HTTPS (sslRequired=external)。
# 首次拿 admin token 时伪造 X-Forwarded-For 为内网地址以引导; 之后把 realm 的 sslRequired 设为 none。
# 切换 HTTPS 后 IS_HTTP 为 False, 这些都不再启用。
BOOT_XFF = {"X-Forwarded-For": "10.0.0.1"} if IS_HTTP else {}


def http(method, path, body=None, token=None, form=None, extra=None):
    data, headers = None, dict(extra or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers
        except Exception:
            return e.code, None, e.headers


def admin_token():
    pw = ssm_get(P_ADMIN)
    if not pw:
        sys.exit(f"SSM {P_ADMIN} 不存在, 请先运行 deploy.sh")
    deadline = time.time() + 600
    while True:
        try:
            st, js, _ = http("POST", "/realms/master/protocol/openid-connect/token", form={
                "grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": pw}, extra=BOOT_XFF)
            if st == 200:
                return js["access_token"]
            print(f"admin login HTTP {st}, 重试...")
        except Exception as e:
            print(f"Keycloak 未就绪 ({type(e).__name__}), 重试...")
        if time.time() > deadline:
            sys.exit("等待 Keycloak 超时")
        time.sleep(15)


def need(st, ok, what):
    if st not in ok:
        sys.exit(f"{what} 失败: HTTP {st}")


def main():
    tok = admin_token()
    print("admin 登录成功")
    ssl = "none" if IS_HTTP else "external"
    if IS_HTTP:
        st, m, _ = http("GET", "/admin/realms/master", token=tok, extra=BOOT_XFF)
        need(st, (200,), "读取 master realm")
        st, _, _ = http("PUT", "/admin/realms/master", {**m, "sslRequired": "none"}, tok, extra=BOOT_XFF)
        need(st, (204,), "master sslRequired=none")

    # realm
    realm = {"realm": REALM, "enabled": True, "accessTokenLifespan": 900, "sslRequired": ssl}
    st, _, _ = http("GET", f"/admin/realms/{REALM}", token=tok)
    if st == 404:
        st, _, _ = http("POST", "/admin/realms", realm, tok)
        need(st, (201,), "创建 realm")
        print("realm 已创建:", REALM)
    else:
        need(st, (200,), "读取 realm")
        st, _, _ = http("PUT", f"/admin/realms/{REALM}", realm, tok)
        need(st, (204,), "更新 realm")
        print("realm 已存在, 已更新")

    # client
    client = {
        "clientId": CLIENT_ID, "enabled": True, "protocol": "openid-connect",
        "publicClient": False, "clientAuthenticatorType": "client-secret",
        "directAccessGrantsEnabled": True, "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
    }
    q = urllib.parse.quote(CLIENT_ID)
    st, lst, _ = http("GET", f"/admin/realms/{REALM}/clients?clientId={q}", token=tok)
    need(st, (200,), "查询 client")
    if lst:
        cid = lst[0]["id"]
        st, _, _ = http("PUT", f"/admin/realms/{REALM}/clients/{cid}", {**lst[0], **client}, tok)
        need(st, (204,), "更新 client")
    else:
        st, _, hd = http("POST", f"/admin/realms/{REALM}/clients", client, tok)
        need(st, (201,), "创建 client")
        cid = hd["Location"].rsplit("/", 1)[1]
    print("client 就绪:", CLIENT_ID)

    # audience mapper
    st, mappers, _ = http("GET", f"/admin/realms/{REALM}/clients/{cid}/protocol-mappers/models", token=tok)
    need(st, (200,), "查询 mapper")
    mapper = {
        "name": f"audience-{AUDIENCE}", "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {"included.custom.audience": AUDIENCE, "access.token.claim": "true",
                   "id.token.claim": "false", "introspection.token.claim": "true"},
    }
    ex = [m for m in mappers if m["name"] == mapper["name"]]
    if ex:
        st, _, _ = http("PUT", f"/admin/realms/{REALM}/clients/{cid}/protocol-mappers/models/{ex[0]['id']}",
                        {**mapper, "id": ex[0]["id"]}, tok)
        need(st, (204,), "更新 mapper")
    else:
        st, _, _ = http("POST", f"/admin/realms/{REALM}/clients/{cid}/protocol-mappers/models", mapper, tok)
        need(st, (201,), "创建 mapper")
    print("audience mapper 就绪 ->", AUDIENCE)

    # client secret -> SSM
    st, sec, _ = http("GET", f"/admin/realms/{REALM}/clients/{cid}/client-secret", token=tok)
    need(st, (200,), "读取 client secret")
    ssm_put(P_SECRET, sec["value"])
    print("client secret 已写入 SSM", P_SECRET)

    # users
    for name, param in USERS.items():
        pw = ssm_get(param)
        if not pw:
            pw = rand_pw()
            ssm_put(param, pw)
        user = {"username": name, "enabled": True, "emailVerified": True,
                "email": f"{name}@example.com", "firstName": name.capitalize(), "lastName": "Test"}
        st, lst, _ = http("GET", f"/admin/realms/{REALM}/users?username={name}&exact=true", token=tok)
        need(st, (200,), "查询用户")
        if lst:
            uid = lst[0]["id"]
            st, _, _ = http("PUT", f"/admin/realms/{REALM}/users/{uid}", user, tok)
            need(st, (204,), "更新用户")
        else:
            st, _, hd = http("POST", f"/admin/realms/{REALM}/users", user, tok)
            need(st, (201,), "创建用户")
            uid = hd["Location"].rsplit("/", 1)[1]
        st, _, _ = http("PUT", f"/admin/realms/{REALM}/users/{uid}/reset-password",
                        {"type": "password", "value": pw, "temporary": False}, tok)
        need(st, (204,), "设置密码")
        print("用户就绪:", name, "-> SSM", param)
    print("完成. issuer:", f"{BASE}/realms/{REALM}")


if __name__ == "__main__":
    main()
