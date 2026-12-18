from django.db import migrations

# Frozen here rather than imported from rules.py, so this migration's behaviour never changes if that module is edited later.
OWASP_2021_TO_2025 = {
    'A01 Broken Access Control': 'A01:2025 Broken Access Control',
    'A05 Security Misconfiguration': 'A02:2025 Security Misconfiguration',
    'A06 Vulnerable and Outdated Components': 'A03:2025 Software Supply Chain Failures',
    'A02 Cryptographic Failures': 'A04:2025 Cryptographic Failures',
    'A03 Injection': 'A05:2025 Injection',
    'A04 Insecure Design': 'A06:2025 Insecure Design',
    'A07 Identification and Authentication Failures': 'A07:2025 Authentication Failures',
    'A08 Software and Data Integrity Failures': 'A08:2025 Software or Data Integrity Failures',
    'A09 Security Logging and Monitoring Failures': 'A09:2025 Security Logging and Alerting Failures',
    'A10 Mishandling of Exceptional Conditions': 'A10:2025 Mishandling of Exceptional Conditions',
}


def forwards(apps, schema_editor):
    SecFinding = apps.get_model('securitytesting', 'SecFinding')
    for old, new in OWASP_2021_TO_2025.items():
        SecFinding.objects.filter(owasp=old).update(owasp=new)


def backwards(apps, schema_editor):
    SecFinding = apps.get_model('securitytesting', 'SecFinding')
    for old, new in OWASP_2021_TO_2025.items():
        SecFinding.objects.filter(owasp=new).update(owasp=old)


class Migration(migrations.Migration):

    dependencies = [
        ('securitytesting', '0005_remove_seclinkscan_max_pages'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
