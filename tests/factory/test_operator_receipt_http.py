from base64 import b64encode
from contextlib import contextmanager
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import ssl
import threading

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from jiuwenswarm.factory import operator_entrypoint as operator, operator_http


REVISION = 'a' * 40
TOKEN = 'fixture-cockpit-token'
SLOTS_PATH = '/api/factory/cockpit/slots'


@pytest.fixture
def private_tls(tmp_path, monkeypatch):
    monkeypatch.delenv('SSL_CERT_FILE', raising=False)
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN_FILE', raising=False)
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', TOKEN)
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    now = datetime.datetime.now(datetime.timezone.utc)

    def issue(name, issuer=None, san=None):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=1)))
        builder = builder.add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        if san is not None:
            builder = builder.add_extension(x509.SubjectAlternativeName([san]), critical=False)
        issuer_cert, issuer_key = issuer or (None, key)
        builder = builder.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        if issuer_cert is None:
            builder = builder.add_extension(x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ), critical=True)
        else:
            issuer_id = issuer_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
            builder = builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer_id),
                                            critical=False)
        return builder.issuer_name(issuer_cert.subject if issuer_cert else subject).sign(issuer_key, hashes.SHA256()), key

    ca, wrong_ca = issue('Fixture CA'), issue('Unrelated Fixture CA')
    for file_name, (cert, _) in [('ca.pem', ca), ('wrong-ca.pem', wrong_ca)]:
        (tmp_path / file_name).write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    def server_context(*, hostname_matches):
        san = x509.IPAddress(ip_address('127.0.0.1')) if hostname_matches else x509.DNSName('wrong.example')
        cert, key = issue('Fixture listener', ca, san)
        cert_path, key_path = tmp_path / 'server.pem', tmp_path / 'server.key'
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        return context

    return server_context


@pytest.fixture
def cockpit_tls(private_tls):
    @contextmanager
    def start(hostname_matches):
        context = private_tls(hostname_matches=hostname_matches)
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get('Authorization')
                requests.append((self.path, auth))
                self.send_response(200 if auth else 401)
                self.send_header('X-Factory-Service', 'cockpit.tailnet')
                self.send_header('X-Factory-Revision', REVISION)
                self.send_header('X-Factory-Revision-Source', 'build_metadata')
                self.end_headers()
                self.wfile.write(b'{"slots": []}' if auth else b'')

            def log_message(self, *_args):
                pass

        class Server(ThreadingHTTPServer):
            def finish_request(self, request, client_address):
                request.settimeout(3)
                try:
                    tls = context.wrap_socket(request, server_side=True)
                except (ssl.SSLError, TimeoutError):
                    return
                with tls:
                    super().finish_request(tls, client_address)

        try:
            server = Server(('127.0.0.1', 0), Handler)
        except PermissionError as exc:
            pytest.skip(f'Loopback socket denied by sandbox: {exc}')

        with server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f'https://127.0.0.1:{server.server_port}', requests
            finally:
                server.shutdown()
                thread.join(timeout=3)

    return start


@pytest.mark.parametrize('ca_file,hostname_matches', [
    ('ca.pem', True), ('wrong-ca.pem', True), ('ca.pem', False), (None, True),
], ids=['private-ca', 'untrusted-ca', 'hostname-mismatch', 'default-trust'])
def test_cockpit_receipt_over_real_tls(cockpit_tls, tmp_path, monkeypatch, capsys, ca_file, hostname_matches):
    if ca_file:
        monkeypatch.setenv('SSL_CERT_FILE', str(tmp_path / ca_file))
    key_log = tmp_path / 'tls-key.log'
    monkeypatch.setenv('SSLKEYLOGFILE', str(key_log))
    trusted = ca_file == 'ca.pem' and hostname_matches
    basic = b64encode(f'operator:{TOKEN}'.encode()).decode()

    with cockpit_tls(hostname_matches) as (url, requests):
        assert operator.main(['smoke', 'cockpit', 'access', '--url', url, '--require-auth',
                              '--expect-revision', REVISION]) == (0 if trusted else 69)
        captured = capsys.readouterr()
        result = json.loads(captured.out)
        assert TOKEN not in captured.out + captured.err
        assert basic not in captured.out + captured.err
        assert str(tmp_path) not in captured.out + captured.err
        assert not key_log.exists()
        if trusted:
            assert result['credential_protected_read'] is True
            assert result['server_revision_status'] == 'matched'
            assert requests == [(SLOTS_PATH, None), (SLOTS_PATH, f'Basic {basic}')]
        else:
            assert result['problems'][0]['code'] == 'tls_certificate_verification_failed'
            assert 'http_status' not in result
            with pytest.raises(operator_http.ProbeError, match='^tls_certificate_verification_failed$'):
                operator_http.request(url + SLOTS_PATH, basic=basic)
            assert requests == []


def test_cockpit_receipt_reports_invalid_ca_without_exposing_path_or_token(tmp_path, monkeypatch, capsys):
    ca_file = tmp_path / 'malformed-ca.pem'
    ca_file.write_text('invalid certificate data')
    monkeypatch.setenv('SSL_CERT_FILE', str(ca_file))
    monkeypatch.delenv('COCKPIT_OPERATOR_TOKEN_FILE', raising=False)
    monkeypatch.setenv('COCKPIT_OPERATOR_TOKEN', TOKEN)

    assert operator.main(['smoke', 'cockpit', 'access', '--url', 'https://127.0.0.1:5175', '--require-auth']) == 69
    captured = capsys.readouterr()
    assert json.loads(captured.out)['problems'][0]['code'] == 'tls_trust_configuration_invalid'
    for private_value in (TOKEN, str(ca_file), 'invalid certificate data'):
        assert private_value not in captured.out + captured.err


def _handshake(client_context, server_context):
    client_recv, client_send, server_recv, server_send = [ssl.MemoryBIO() for _ in range(4)]
    client = client_context.wrap_bio(client_recv, client_send, server_hostname='127.0.0.1')
    server = server_context.wrap_bio(server_recv, server_send, server_side=True)

    def advance(peer, output, remote_input):
        try:
            peer.do_handshake()
            done = True
        except ssl.SSLWantReadError:
            done = False
        if output.pending:
            remote_input.write(output.read())
        return done

    for _ in range(10):
        client_done = advance(client, client_send, server_recv)
        server_done = advance(server, server_send, client_recv)
        if client_done and server_done:
            return
    pytest.fail('TLS handshake did not complete')


@pytest.mark.parametrize('ca_file,hostname_matches,expected', [
    ('ca.pem', True, None),
    ('ca.pem', False, 'tls_certificate_verification_failed'),
    ('wrong-ca.pem', True, 'tls_certificate_verification_failed'),
    ('missing.pem', True, 'tls_trust_configuration_invalid'),
])
async def test_https_trust_settings_and_wrapped_handshake_errors(private_tls, tmp_path, monkeypatch,
                                                              ca_file, hostname_matches, expected):
    monkeypatch.setenv('SSL_CERT_FILE', str(tmp_path / ca_file))
    server_context = private_tls(hostname_matches=hostname_matches)

    def transport(*, verify, uds, trust_env, retries):
        assert (uds, trust_env, retries) == (None, False, 0)
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert verify.check_hostname

        def respond(_request):
            try:
                _handshake(verify, server_context)
            except ssl.SSLCertVerificationError:
                # The network stack can supply the TLS failure via context even when it suppresses its display.
                raise httpx.ConnectError('secret upstream error text') from None
            return httpx.Response(200, stream=httpx.ByteStream(b'{"slots": []}'))

        return httpx.MockTransport(respond)

    monkeypatch.setattr(operator_http.httpx, 'AsyncHTTPTransport', transport)
    route = 'https://127.0.0.1:5175' + SLOTS_PATH
    if expected is None:
        assert (await operator_http._request_async(route, deadline=8)).body == {'slots': []}
    else:
        with pytest.raises(operator_http.ProbeError, match=f'^{expected}$'):
            await operator_http._request_async(route, deadline=8)


async def test_https_keeps_httpx_default_trust_without_explicit_ca(monkeypatch):
    monkeypatch.delenv('SSL_CERT_FILE', raising=False)

    def transport(**kwargs):
        assert kwargs == {'uds': None, 'trust_env': False, 'retries': 0}
        return httpx.MockTransport(lambda _: httpx.Response(204))

    monkeypatch.setattr(operator_http.httpx, 'AsyncHTTPTransport', transport)
    assert (await operator_http._request_async('https://127.0.0.1:5175', deadline=8)).status == 204
