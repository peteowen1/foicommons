# Australian Historical Bulk-OCR Feasibility Audit (Jan 2027)

Evaluated on 2 January 2027 after Nicholas Decker & Transcription Collective published the 1940 US Census (`trans-co/us-census`, 134.2M rows) and R. G. Dun firm directories (`captgouda24/r-g-dun`, 40.6M rows) from public-domain US government scans.

## 1. Why There Is No Direct 20th-Century Australian Census Equivalent

- Unlike the US (72-year release rule, NARA AWS S3 bulk scans), Australia **destroyed** all name-identified Commonwealth Census forms from **1911 through 1996** under the *Census and Statistics Act 1905*.
- Opt-in retention began with the 2001 Census under a 99-year lock — the earliest batch opens in **2100**.

## 2. Clean-Room Source & `robots.txt` Audit (2 January 2027)

Hard politeness rule (`CLAUDE.md`): always inspect `robots.txt` and terms before touching a host; never bypass a disallow, paywall, or Cloudflare block.

| Candidate Collection | Closest US Analogue | Access / `robots.txt` Finding (2 Jan 2027) | Action |
| :--- | :--- | :--- | :--- |
| **City of Sydney *Sands Directories* (1858–1933)** | **R. G. Dun** (75 years of Sydney firms, trades, residents, streets; public domain pre-1933) | Landing page (`https://archives.cityofsydney.nsw.gov.au/nodes/view/63714`) is open, **BUT** `https://archives.cityofsydney.nsw.gov.au/robots.txt` explicitly sets `Disallow: /nodes/download` and `Disallow: /assets/downloadwiz/`, which serve the PDF downloads (`/nodes/download/63714`). Internet Archive search returned `0` Sands Directory Sydney / Sands & McDougall Melbourne scans. | **Do not scrape.** Send permission/bulk-export request below to City of Sydney Archives. |
| **Historical Australian Electoral Rolls (1903–1980s)** | US Census substitute (compulsory adult enrolment: name, address, occupation) | Digitised largely behind Ancestry / Findmypast paywalls or library microform; no open public bulk S3 scan archive. Copying commercial scans violates terms. | **Blocked** unless a State Library / NLA releases open bulk scans. |
| **NAA WWI Service Dossiers (Series B2455, ~376k soldiers)** | US Census microdata (height, occupation, birthplace, postcode) | Digitised on NAA RecordSearch, but no bulk open dump and RecordSearch uses Cloudflare bot mitigation. | **Blocked** without formal NAA research data-sharing agreement. |
| **ABS Official Year Books (1908–2012)** | Century-long uniform statistical panel | `abs.gov.au` was in scheduled precautionary maintenance on 2 Jan 2027 (returning 9am AEDT 4 Jan 2027). Re-check `robots.txt` and archive links after 4 Jan 2027. | **Re-check after 4 Jan 2027.** |

## 3. Draft Permission Request — City of Sydney Archives (*Sands Directories*, 1858–1933)

**Pete sends this himself** via City of Sydney Archives contact / research enquiry (`https://archives.cityofsydney.nsw.gov.au/pages/contact/`). Not sent.

```text
Subject: Research permission / bulk PDF access request — Sands Directories (1858–1933)

Hi City of Sydney Archives team,

I run an independent, non-commercial Australian open-data project (Public Figures — https://publicfigures.com.au) that turns public-domain government records into clean, free research datasets with full attribution back to the holding archive.

Your digitised Sands Sydney, Suburban and Country Commercial Directories (1858–1933) are an extraordinary public-domain historical resource, and I would love to run an open-source OCR and structured-table extraction pass across the series to release a free, searchable Parquet/CSV dataset of historical Sydney businesses, trades, and street listings (with full attribution and links back to City of Sydney Archives, without republishing the underlying PDFs).

I checked archives.cityofsydney.nsw.gov.au/robots.txt before doing anything and saw that /nodes/download and /assets/downloadwiz/ are disallowed for automated access, so I have not run any crawler. Is there an approved way for an independent researcher to obtain a bulk copy of the Sands Directory PDFs (or an approved polite download rate/API) for non-commercial open-research transcription?

Happy to share all resulting structured datasets and accuracy audits back with the City of Sydney Archives under CC BY 4.0.

Thanks very much,
Pete Owen
https://publicfigures.com.au
```
