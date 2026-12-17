"""A JWT the person builds and signs by hand, to call an API that expects a bearer token (the API itself is never
asked for one). Supports HMAC (a shared secret) and RSA / ECDSA (a private key, PEM). The token is never stored:
the caller decides whether to put it in a variable."""
import base64
import json


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


HMAC_ALGS = {'HS256': 'sha256', 'HS384': 'sha384', 'HS512': 'sha512'}
RSA_ALGS = {'RS256': 'sha256', 'RS384': 'sha384', 'RS512': 'sha512'}
EC_ALGS = {'ES256': ('sha256', 32), 'ES384': ('sha384', 48), 'ES512': ('sha512', 66)}
ALGS = sorted(set(HMAC_ALGS) | set(RSA_ALGS) | set(EC_ALGS))


def _sign_hmac(alg, signing_input, secret):
    import hashlib
    import hmac
    if not secret:
        raise ValueError('Give the shared secret.')
    return hmac.new(secret.encode('utf-8'), signing_input, getattr(hashlib, HMAC_ALGS[alg])).digest()


def _load_private_key(pem):
    from cryptography.hazmat.primitives import serialization
    if not pem.strip():
        raise ValueError('Paste the private key (PEM).')
    try:
        return serialization.load_pem_private_key(pem.encode('utf-8'), password=None)
    except (ValueError, TypeError) as e:
        raise ValueError(f'Could not read the private key: {e}') from e


def _sign_rsa(alg, signing_input, pem):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = _load_private_key(pem)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError(f'That is not an RSA private key, needed for {alg}.')
    return key.sign(signing_input, padding.PKCS1v15(), getattr(hashes, RSA_ALGS[alg].upper())())


def _sign_ec(alg, signing_input, pem):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    key = _load_private_key(pem)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError(f'That is not an EC (elliptic curve) private key, needed for {alg}.')
    digest, size = EC_ALGS[alg]
    der = key.sign(signing_input, ec.ECDSA(getattr(hashes, digest.upper())()))
    r, s = decode_dss_signature(der)
    return r.to_bytes(size, 'big') + s.to_bytes(size, 'big')


EC_CURVES = {'ES256': 'SECP256R1', 'ES384': 'SECP384R1', 'ES512': 'SECP521R1'}


def generate_key(alg):
    """-> dict for the 'Generate a new key' button: {'secret': ...} for HMAC, or {'private_key', 'public_key'}
    (PEM) for RSA/EC. Raises ValueError for an unknown algorithm. Nothing here is saved or logged."""
    if alg in HMAC_ALGS:
        import secrets
        return {'secret': secrets.token_urlsafe(32)}
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    if alg in RSA_ALGS:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    elif alg in EC_ALGS:
        key = ec.generate_private_key(getattr(ec, EC_CURVES[alg])())
    else:
        raise ValueError(f'Unknown algorithm "{alg}".')
    private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode('ascii')
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')
    return {'private_key': private_pem, 'public_key': public_pem}


def encode(header, payload, alg, secret='', private_key=''):
    """-> (token, '') or (None, error). header/payload are plain dicts; alg/kid are added to the header here."""
    if alg not in ALGS:
        return None, f'Unknown algorithm "{alg}".'
    full_header = {'alg': alg, 'typ': 'JWT', **{k: v for k, v in header.items() if v not in (None, '')}}
    try:
        signing_input = b64url(json.dumps(full_header, separators=(',', ':')).encode()) + '.' + \
            b64url(json.dumps(payload, separators=(',', ':')).encode())
        signing_input = signing_input.encode('ascii')
        if alg in HMAC_ALGS:
            sig = _sign_hmac(alg, signing_input, secret)
        elif alg in RSA_ALGS:
            sig = _sign_rsa(alg, signing_input, private_key)
        else:
            sig = _sign_ec(alg, signing_input, private_key)
    except ValueError as e:
        return None, str(e)
    except Exception as e:      # noqa: BLE001 - a bad key/claims must become a message, not a 500
        return None, f'Could not sign the token: {e}'
    return signing_input.decode('ascii') + '.' + b64url(sig), ''
