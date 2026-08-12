# POL-005: Information Security Requirements for Vendors

**Owner:** Chief Information Security Officer
**Applies to:** Vendors with access to Company systems, networks or data

## Requirements

1. Vendors handling Company data must hold a current **ISO 27001** certification or an
   equivalent independently audited control framework (SOC 2 Type II).
2. Data must be encrypted **in transit (TLS 1.2 or above)** and **at rest (AES-256)**.
3. Vendor personnel with access to production systems must use multi-factor
   authentication and be subject to background screening.
4. The vendor must support **annual security audits** and penetration tests by the
   Company or its nominated assessor. Refusal of audit rights is a **high** violation.
5. Known critical vulnerabilities must be remediated within 15 days, high within 30 days.
6. Subprocessors with data access must be disclosed and approved in advance.

## Red flags

- No certification named, or a self-attestation offered in place of an audit
- "The Vendor shall not be obliged to permit audits or inspections"
- Encryption described only as "industry standard" with no specification
- Unrestricted right to appoint subcontractors with data access
