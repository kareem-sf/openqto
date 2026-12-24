# Commercial Licensing & Additional Permissions - OpenQTO

**English** - **[العربية](COMMERCIAL.ar.md)**

OpenQTO is **Source-Available** and dual-licensed: free for personal study, students, and independent solo freelancers, and commercially licensed for engineering offices, consultancies, contractors, and companies.

This document sets out:
1. **Explicit Additional Permissions** granted by Kareem Safwat on top of the [`PolyForm Noncommercial License 1.0.0`](LICENSE).
2. **Commercial License tiers, terms, and offline activation** for teams and organizations.

---

## 1. Who Can Use OpenQTO for Free?

In addition to all noncommercial uses permitted under the [`PolyForm Noncommercial License 1.0.0`](LICENSE), Kareem Safwat (as sole copyright holder and licensor) grants the following **Additional Permissions**:

1. **Personal, Student & Educational Use (Free Forever):** Personal study, university coursework, academic research, and noncommercial testing.
2. **Independent Solo Freelancers (Free):** An individual engineer working strictly on their own account as a **one-person independent freelancer** (not an employee, partner, or team member using OpenQTO for an organization with 2 or more people) is granted permission to use unmodified OpenQTO free of charge for independent freelance QTO work, provided all copyright/license notices, built-in edition watermarks/stamps, print footers, and embedded provenance metadata remain intact.
3. **14-Day Commercial Evaluation for Offices & Companies (Free):** Any engineering office, consultancy, contracting firm, or commercial organization may evaluate OpenQTO internally on real project drawings for up to **14 calendar days** at no cost before deciding whether to purchase a Commercial License.

---

## 2. Who Needs a Commercial License?

A paid **Commercial License** is required after the 14-day evaluation period for:

- Any **engineering consultancy, technical office, contracting company, subcontractor, real-estate developer, or commercial organization** with **2 or more individuals** (employees and/or contractors combined).
- **Single-employee use inside a company:** If you are employed by (or acting on behalf of) a company or office with 2 or more people and use OpenQTO for company work - even if you are currently the only engineer running it - your company requires a Commercial License after the 14-day evaluation period.
- **Commercial redistribution, white-labeling, or SaaS/API hosting** (requires a separate Enterprise / OEM agreement).

> **Note on Government Institutions:** Basic, unmodified self-service use by qualifying government institutions is covered by Section *Noncommercial Organizations* of the [`PolyForm Noncommercial License 1.0.0`](LICENSE). Government bodies requiring priority technical support, team onboarding, custom Excel/BOQ templates, official procurement invoices, or commercial attribution keys require a Commercial / Enterprise agreement.

---

## 3. Commercial License Tiers

Commercial licenses are priced **per legal entity (by office/team size)** - no intrusive per-seat tracking, no license servers, and zero telemetry.

| Tier | Team Size | What Is Included |
|---|---|---|
| **Small Office** | Up to **5 engineers** | Commercial rights for 1 legal entity • Official Commercial License Certificate & Invoice • Offline signed `openqto-license.json` + branded `openqto-skill.zip` (removes Free-Edition Excel watermark & proof stamp cleanly and embeds **`Licensed to: Your Company`** in print footers and file provenance) • 12 months of updates + **Perpetual Fallback** • Direct email/WhatsApp support & priority drawing-issue fixes (**48 business hours** response) |
| **Company** | Up to **20 engineers** | Everything in **Small Office** for up to 20 engineers • Faster priority support (**24 business hours** response) • **60-minute live online Onboarding session** for your Technical Office team |
| **Enterprise** | **20+ / Unlimited** engineers | Everything in **Company** for unlimited engineers & branches • **Custom Excel & BOQ Templates** (company branding/logo + custom POMI/NRM2/CSI rules) • Formal procurement quotes, POs & custom SLAs |

*(Custom Excel & BOQ template customization is also available as a paid add-on for Small Office and Company licenses.)*

---

## 4. Key Commercial Terms (Built for Zero Lock-In)

- **Annual Term with Perpetual Fallback:** Every Commercial License includes 12 months of feature updates, bug fixes, and direct support. If you decide not to renew after 12 months, **you keep the perpetual right to use any OpenQTO version released during your paid term forever** - nothing expires, disables, or phones home. Only new releases published after your update term require renewal.
- **Renewal Pricing:** Renewal is optional and billed at the prevailing list price at the time of renewal (no mandatory auto-lock-in).
- **100% Offline & Private:** OpenQTO never phones home, collects zero telemetry, and keeps every `.dwg`, `.dxf`, and `.ifc` drawing strictly inside your environment. Your commercial license is verified locally using an offline Ed25519 cryptographic signature.
- **Instant Activation Across All AI Platforms:**
  - **ChatGPT, Claude & Gemini (Web / Desktop):** You receive a ready-to-upload **`openqto-skill-<company>.zip`** pre-loaded with your `openqto-license.json` - upload once and every Excel workbook and visual proof exports completely free of Free-Edition watermarks/stamps, with `Licensed to: <Your Company>` embedded in print footers and file provenance.
  - **Cursor, Antigravity, Claude Code, Codex & Local CLI:** Run `openqto license activate openqto-license.json` once (or set `OPENQTO_LICENSE_KEY`), verify anytime offline with `openqto license status`, and audit any deliverable with `openqto license inspect <file>`.

---

## 5. How to Request a Quote

Pricing is tailored by tier and region (**USD** for international & GCC firms, with **localized regional pricing** available for organizations operating in Egypt and developing markets).

To receive a quick quote (typically within 1 business day), contact **Kareem Safwat**:

- **Email:** [kareem@kareemsafwat.com](mailto:kareem@kareemsafwat.com)
- **LinkedIn / Website:** [kareemsafwat.com](https://kareemsafwat.com)

Please include:
1. Your **company / engineering office name** and **country**.
2. Your target tier (**Small Office ≤5**, **Company ≤20**, or **Enterprise 20+**).
3. Your preferred AI platform (**Claude**, **ChatGPT**, **Gemini**, **Cursor**, or local CLI).

**Payment Options:**
- **International & GCC (USD):** Credit/debit card checkout with automated global tax/VAT invoices (Merchant of Record) or direct bank transfer for larger agreements.
- **Egypt (Local Regional Pricing in EGP):** Direct local settlement via **InstaPay** or local Egyptian bank transfer.

---

## 6. Frequently Asked Questions

**Does the free version lock out any core takeoff math?**
No. All core CAD/BIM geometry calculations are identical. The Commercial License grants legal commercial usage rights for offices/companies, removes Free-Edition Excel watermarks and proof corner stamps cleanly, embeds your company's verified attribution in print footers and file provenance metadata, provides an official License Certificate and invoice, and includes priority support and onboarding.

**Can we test OpenQTO on real company drawings before buying?**
Yes - every office and company gets a **14-day free internal evaluation** with no signup or credit card required.

**What happens if our license is not renewed after a year?**
Your right to use every OpenQTO version released during your paid 12-month term continues **permanently** (Perpetual Fallback). You only need to renew if you want newer versions released after your update end date or continued priority support.
