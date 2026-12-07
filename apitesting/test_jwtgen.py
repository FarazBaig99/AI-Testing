import base64
import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import jwtgen


def b64url_decode(s):
    s += '=' * (-len(s) % 4)
    return base64.urlsafe_b64decode(s)


class JwtGenTests(TestCase):
    def test_hmac_round_trips_with_hmac_verify(self):
        import hashlib
        import hmac
        token, err = jwtgen.encode({}, {'sub': '1'}, 'HS256', secret='topsecret')
        self.assertEqual(err, '')
        h, p, s = token.split('.')
        self.assertEqual(json.loads(b64url_decode(h)), {'alg': 'HS256', 'typ': 'JWT'})
        self.assertEqual(json.loads(b64url_decode(p)), {'sub': '1'})
        expected = hmac.new(b'topsecret', f'{h}.{p}'.encode(), hashlib.sha256).digest()
        self.assertEqual(b64url_decode(s), expected)

    def test_wrong_secret_gives_a_different_signature(self):
        t1, _ = jwtgen.encode({}, {'sub': '1'}, 'HS256', secret='a')
        t2, _ = jwtgen.encode({}, {'sub': '1'}, 'HS256', secret='b')
        self.assertNotEqual(t1, t2)

    def test_missing_secret_is_an_error(self):
        token, err = jwtgen.encode({}, {}, 'HS256', secret='')
        self.assertIsNone(token)
        self.assertIn('secret', err)

    def test_kid_is_included_in_header_when_given(self):
        token, err = jwtgen.encode({'kid': 'k1'}, {}, 'HS256', secret='x')
        header = json.loads(b64url_decode(token.split('.')[0]))
        self.assertEqual(header['kid'], 'k1')

    def test_unknown_algorithm(self):
        token, err = jwtgen.encode({}, {}, 'none', secret='x')
        self.assertIsNone(token)
        self.assertIn('Unknown algorithm', err)

    def test_rsa_signature_verifies_with_the_public_key(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        token, err = jwtgen.encode({}, {'sub': '1'}, 'RS256', private_key=pem)
        self.assertEqual(err, '')
        h, p, s = token.split('.')
        key.public_key().verify(b64url_decode(s), f'{h}.{p}'.encode(), padding.PKCS1v15(), hashes.SHA256())

    def test_ec_signature_verifies_with_the_public_key(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(encoding=__import__('cryptography.hazmat.primitives.serialization', fromlist=['Encoding']).Encoding.PEM,
                                format=__import__('cryptography.hazmat.primitives.serialization', fromlist=['PrivateFormat']).PrivateFormat.PKCS8,
                                encryption_algorithm=__import__('cryptography.hazmat.primitives.serialization', fromlist=['NoEncryption']).NoEncryption()).decode()
        token, err = jwtgen.encode({}, {'sub': '1'}, 'ES256', private_key=pem)
        self.assertEqual(err, '')
        h, p, sig = token.split('.')
        raw = b64url_decode(sig)
        r, s = int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big')
        der = encode_dss_signature(r, s)
        key.public_key().verify(der, f'{h}.{p}'.encode(), ec.ECDSA(hashes.SHA256()))

    def test_wrong_key_type_is_a_readable_error(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        token, err = jwtgen.encode({}, {}, 'RS256', private_key=pem)
        self.assertIsNone(token)
        self.assertIn('not an RSA', err)

    def test_garbage_private_key_is_a_readable_error(self):
        token, err = jwtgen.encode({}, {}, 'RS256', private_key='not a real key')
        self.assertIsNone(token)
        self.assertIn('Could not read the private key', err)


class JwtViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tester', password='x')
        self.client.force_login(self.user)

    def post(self, **kw):
        return self.client.post(reverse('api_ws_jwt'), json.dumps(kw), content_type='application/json')

    def test_generate_with_form_fields_and_extra_claims(self):
        res = self.post(alg='HS256', secret='s3cret', sub='u1', iss='baignova', exp_minutes='60', iat=True,
                        claims='{"role": "admin"}')
        out = res.json()
        self.assertTrue(out['ok'])
        payload = json.loads(out['payload'])
        self.assertEqual(payload['sub'], 'u1')
        self.assertEqual(payload['iss'], 'baignova')
        self.assertEqual(payload['role'], 'admin')
        self.assertIn('exp', payload)
        self.assertIn('iat', payload)
        self.assertEqual(out['token'].count('.'), 2)

    def test_named_fields_win_over_extra_claims(self):
        out = self.post(alg='HS256', secret='s', sub='named', claims='{"sub": "fromjson"}').json()
        self.assertEqual(json.loads(out['payload'])['sub'], 'named')

    def test_bad_extra_claims_json(self):
        out = self.post(alg='HS256', secret='s', claims='not json').json()
        self.assertFalse(out['ok'])
        self.assertIn('JSON object', out['error'])

    def test_bad_minutes_value(self):
        out = self.post(alg='HS256', secret='s', exp_minutes='abc').json()
        self.assertFalse(out['ok'])
        self.assertIn('exp minutes', out['error'])

    def test_missing_algorithm(self):
        out = self.post(secret='s').json()
        self.assertFalse(out['ok'])

    def test_requires_login(self):
        self.client.logout()
        res = self.post(alg='HS256', secret='s')
        self.assertNotEqual(res.status_code, 200)
