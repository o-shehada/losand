"""Create the site's QZ Tray signing certificate (once).

QZ Tray (the small print helper installed on each POS machine) only prints
silently for websites whose requests are signed with a certificate it trusts.
This makes a self-signed RSA key + certificate for the site:

    sites/<site>/private/qz/private-key.pem   — never leaves the server
    sites/<site>/private/qz/certificate.pem   — public; sent to QZ Tray and
                                                 installed as override.crt on
                                                 each POS machine

`sites/<site>/private/qz` is outside `private/files`, so it is not web-served.
An existing pair is never replaced (that would untrust every POS machine).

Runs automatically on `bench migrate` (see hooks.after_migrate). Idempotent.

Run manually:
    bench --site <site> execute losand.setup.qz_certificate.run
"""

import datetime
import os

import frappe

KEY_FILE = "private-key.pem"
CERT_FILE = "certificate.pem"


def qz_path(filename=""):
	return frappe.get_site_path("private", "qz", filename)


def run():
	key_path, cert_path = qz_path(KEY_FILE), qz_path(CERT_FILE)
	if os.path.exists(key_path) and os.path.exists(cert_path):
		return {"created": False, "certificate": cert_path}

	from cryptography import x509
	from cryptography.hazmat.primitives import hashes, serialization
	from cryptography.hazmat.primitives.asymmetric import rsa
	from cryptography.x509.oid import NameOID

	os.makedirs(qz_path(), exist_ok=True)
	key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
	name = x509.Name([
		x509.NameAttribute(NameOID.COMMON_NAME, f"Los Andalus POS ({frappe.local.site})"),
		x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Los Andalus"),
	])
	now = datetime.datetime.now(datetime.timezone.utc)
	cert = (
		x509.CertificateBuilder()
		.subject_name(name)
		.issuer_name(name)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(days=1))
		.not_valid_after(now + datetime.timedelta(days=365 * 20))
		.add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
		.sign(key, hashes.SHA256())
	)

	with open(key_path, "wb") as f:
		f.write(key.private_bytes(
			serialization.Encoding.PEM,
			serialization.PrivateFormat.TraditionalOpenSSL,
			serialization.NoEncryption(),
		))
	with open(cert_path, "wb") as f:
		f.write(cert.public_bytes(serialization.Encoding.PEM))

	# bench is often run as root while the web workers run as the site owner:
	# hand the files to whoever owns the site folder so the workers can read them.
	site_stat = os.stat(frappe.get_site_path())
	for path in (qz_path(), key_path, cert_path):
		try:
			os.chown(path, site_stat.st_uid, site_stat.st_gid)
		except PermissionError:
			pass
	os.chmod(key_path, 0o600)
	os.chmod(cert_path, 0o644)
	return {"created": True, "certificate": cert_path}
