#!/usr/bin/env python3
"""Configure Apache APISIX (3.x, Admin API) as the HTTPS load balancer for a NiFi 2.x cluster UI/REST API.

  apisix-nifi.py apply   [options]   create/update ssl, upstream and routes (PUT with fixed ids: safe to re-run)
  apisix-nifi.py show    [options]   print what is configured under those ids
  apisix-nifi.py delete  [options]   remove the routes, upstream and ssl again
  apisix-nifi.py render  [options]   print the JSON objects without contacting APISIX (review / standalone mode)

What it creates (ids prefixed with --id, default "nifi"):
  ssl       nifi        server certificate for --host (TLS terminates on APISIX)
  upstream  nifi        the NiFi nodes over HTTPS; sticky by client IP (chash on remote_addr), active + passive checks
  route     nifi        https://HOST/nifi, /nifi-api, /nifi-docs, /nifi-content-viewer -> upstream, with X-Proxy* headers
  route     nifi-root   https://HOST/ -> 302 /nifi/ ; plain http on any path -> https

Only the UI/REST API (nifi.web.https.port) goes through APISIX. Cluster protocol, load-balanced connections,
site-to-site and ZooKeeper stay node-to-node. NiFi side: nifi.web.proxy.host=HOST,HOST:443 on every node and the
OIDC callback https://HOST/nifi-api/access/oidc/callback in the identity provider.

stdlib only. Admin key: --admin-key-file FILE or env APISIX_ADMIN_KEY (never on the command line).
"""
import argparse, json, os, ssl, sys, urllib.error, urllib.request

UI_PATHS = ['/nifi', '/nifi/*', '/nifi-api/*', '/nifi-docs', '/nifi-docs/*', '/nifi-content-viewer', '/nifi-content-viewer/*']
# headers a client must never be able to set: NiFi treats them as proxy/identity information
STRIP = ['X-ProxiedEntitiesChain', 'X-ProxiedEntityAccessToken', 'X-ProxiedEntityGroups',
         'X-ProxyScheme', 'X-ProxyHost', 'X-ProxyPort', 'X-ProxyContextPath', 'X-Forwarded-Context', 'X-Forwarded-Prefix']


def objects(a):
    host, port = a.host, a.public_port
    host_port = host if port == 443 else '%s:%d' % (host, port)
    nodes = []
    for n in a.node:
        h, _, p = n.rpartition(':')
        nodes.append({'host': h or n, 'port': int(p) if h else 8443, 'weight': 1})
    upstream = {
        'name': 'nifi-cluster',
        'desc': 'NiFi 2.x nodes (UI/REST API)',
        'scheme': 'https',
        # NiFi UI requests can be served by any node (they are replicated across the cluster), but the OIDC login
        # round trip and the UI's polling are smoother on one node: keep each client on one node.
        'type': 'chash', 'hash_on': 'vars', 'key': 'remote_addr',
        # Host header + SNI = the node's own name (in its certificate SAN); the public name goes in X-ProxyHost
        'pass_host': 'node',
        'nodes': nodes,
        'timeout': {'connect': 5, 'send': a.timeout, 'read': a.timeout},
        'retries': len(nodes) - 1,
        'keepalive_pool': {'size': 64, 'idle_timeout': 60, 'requests': 1000},
        'checks': {
            'active': {
                'type': 'https', 'http_path': '/nifi-api/flow/about', 'timeout': 5,
                'https_verify_certificate': not a.no_verify_upstream,
                # 401/403 = NiFi is up and serving (the check is unauthenticated); 409/503 = initializing or not
                # ready, 5xx = broken -> take the node out
                'healthy': {'interval': 10, 'successes': 2, 'http_statuses': [200, 401, 403]},
                'unhealthy': {'interval': 5, 'http_failures': 3, 'tcp_failures': 3, 'timeouts': 3,
                              'http_statuses': [409, 500, 502, 503, 504]},
            },
            'passive': {
                'type': 'https',
                'healthy': {'successes': 3, 'http_statuses': [200, 201, 202, 204, 301, 302, 304, 401, 403]},
                'unhealthy': {'http_failures': 5, 'tcp_failures': 3, 'timeouts': 5, 'http_statuses': [502, 503, 504]},
            },
        },
    }
    if not a.no_verify_upstream:
        upstream['tls'] = {'verify': True}  # needs apisix.ssl.ssl_trusted_certificate = the NiFi CA (config.yaml)
    proxy_headers = {'X-ProxyScheme': 'https', 'X-ProxyHost': host, 'X-ProxyPort': str(port),
                     'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': host_port, 'X-Forwarded-Port': str(port)}
    route = {
        'name': 'nifi', 'desc': 'NiFi UI and REST API',
        'hosts': [host], 'uris': UI_PATHS, 'upstream_id': a.id, 'priority': 10,
        'plugins': {
            'redirect': {'http_to_https': True},
            'proxy-rewrite': {'headers': {'remove': STRIP, 'set': proxy_headers}},
        },
    }
    root = {
        'name': 'nifi-root', 'desc': 'https://HOST/ -> /nifi/',
        'hosts': [host], 'uris': ['/', '/*'], 'priority': 0,
        # http_to_https and uri are mutually exclusive in the redirect plugin: an absolute https URI covers both
        'plugins': {'redirect': {'uri': 'https://%s/nifi/' % host_port, 'ret_code': 302}},
    }
    out = {('upstreams', a.id): upstream, ('routes', a.id): route, ('routes', a.id + '-root'): root}
    if a.cert:
        out[('ssls', a.id)] = {'snis': [host], 'cert': open(a.cert).read(), 'key': open(a.key).read()}
    return out


def admin(a, method, kind, oid, body=None):
    key = os.environ.get('APISIX_ADMIN_KEY') or (open(a.admin_key_file).read().strip() if a.admin_key_file else '')
    if not key:
        sys.exit('no admin key: set APISIX_ADMIN_KEY or --admin-key-file')
    req = urllib.request.Request('%s/apisix/admin/%s/%s' % (a.admin_url.rstrip('/'), kind, oid), method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={'X-API-KEY': key, 'Content-Type': 'application/json'})
    ctx = ssl.create_default_context(cafile=a.admin_ca) if a.admin_url.startswith('https') else None
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors='replace')[:400]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('action', choices=['apply', 'show', 'delete', 'render'])
    p.add_argument('--host', required=True, help='public name users open, e.g. nifi.example.com')
    p.add_argument('--public-port', type=int, default=443)
    p.add_argument('--node', action='append', required=True, help='NiFi node HOST[:PORT] (default port 8443); repeat')
    p.add_argument('--cert', help='PEM certificate (+ chain) for --host')
    p.add_argument('--key', help='PEM private key for --cert')
    p.add_argument('--timeout', type=int, default=300, help='upstream send/read timeout in seconds (default 300)')
    p.add_argument('--no-verify-upstream', action='store_true', help="don't verify the node certificates (lab only)")
    p.add_argument('--id', default='nifi', help='object id prefix (default nifi)')
    p.add_argument('--admin-url', default='http://127.0.0.1:9180')
    p.add_argument('--admin-key-file')
    p.add_argument('--admin-ca', help='CA for an https Admin API')
    a = p.parse_args()
    if bool(a.cert) != bool(a.key):
        p.error('--cert and --key go together')

    objs = objects(a)
    if a.action == 'render':
        for (kind, oid), body in objs.items():
            if kind == 'ssls':
                body = dict(body, key='<private key omitted>')
            print('# PUT /apisix/admin/%s/%s\n%s\n' % (kind, oid, json.dumps(body, indent=2)))
        return
    order = list(objs)  # ssl, upstream before routes on apply; reverse on delete
    order.sort(key=lambda k: {'ssls': 0, 'upstreams': 1, 'routes': 2}[k[0]], reverse=(a.action == 'delete'))
    if a.action == 'delete' and not a.cert:
        order.append(('ssls', a.id))
    rc = 0
    for kind, oid in order:
        if a.action == 'apply':
            code, res = admin(a, 'PUT', kind, oid, objs[(kind, oid)])
        elif a.action == 'show':
            code, res = admin(a, 'GET', kind, oid)
            if code == 200 and kind == 'ssls':
                res = {'snis': (res.get('value') or {}).get('snis')}
            print('# %s/%s -> %s\n%s' % (kind, oid, code, json.dumps(res, indent=2) if isinstance(res, dict) else res))
            continue
        else:
            code, res = admin(a, 'DELETE', kind, oid)
        ok = code in (200, 201) or (a.action == 'delete' and code == 404)
        print('%-4s %s %s/%s -> %s%s' % ('ok' if ok else 'FAIL', a.action, kind, oid, code, '' if ok else ' ' + str(res)))
        rc |= not ok
    if a.action == 'apply' and not a.cert:
        print('note: no --cert given; an ssl object with sni %s must already exist for https to work' % a.host)
    sys.exit(rc)


if __name__ == '__main__':
    main()
