# Griffcontrol

Griffcontrol is a simple Flask app for managing the operations side of a Student Investment Fund.\
It covers members, assets, pitches, voting, attendance and reporting.

## How to run the app locally

Start PostgreSQL and use Python 3.12 or newer.\
Create a virtual environment with `python3 -m venv .venv` if needed.\
Run these commands from the project directory.

```sh
.venv/bin/python -m pip install -r requirements.txt
cp -n config.example.toml config.toml
chmod 600 config.toml
.venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'
```

Paste the generated key into `secret_key` under `[app]`.\
Set `secure_cookie = false` for local HTTP and fill in the database connection if it differs from the sample.

```sh
.venv/bin/python -m setup.setup_db
.venv/bin/python -m flask --app griffcontrol run --port 5001
```

The first setup asks for a Superadmin name, email and password.\
Use at least eight characters and two punctuation marks.

Open [localhost:5001](http://127.0.0.1:5001) and sign in.

## Workbooks

To try the app with sample data, run:

```sh
.venv/bin/python -m setup.legacy_data setup/Griffcontrol_Toy_Data.xlsx
```

You can pass your own workbook instead.\
The importer fills empty tables.\
Use `setup.setup_db --schema-only` to prepare the schema before setting up accounts.

## Backups

```sh
.venv/bin/python -m setup.backup_db dump ~/Downloads/griffcontrol.dump
.venv/bin/python -m setup.backup_db restore ~/Downloads/griffcontrol.dump --database griffcontrol_recovery
```

A restore needs an empty database and creates it if needed.\
Keep dumps private because they contain member data and password hashes.\
To clear the local app tables, run `.venv/bin/python -m setup.reset_db` and confirm at the prompt.

## Member access

In **Members**, open an active member and create a setup or reset link under **Sign-in access**.\
Share the link privately.\
Members can change their password from **My details** and revise ballots until voting closes.

In **Reporting**, choose a year and report.\
Use **Anonymise data** to export member IDs in place of names.

## Removing members

Only Superadmins can remove members. Both actions require confirmation.

- **Delete member** permanently removes the member, their sign-in account and their enrolments.
  - This option appears when there are no linked votes, meeting records, pitches or legacy source rows.
- **Archive member** sets the status to **Archived** and keeps the member’s history.
  - The member loses sign-in access, and their details and enrolments become read-only.

## Deployment

Keep the production TOML file outside the repository and set `GRIFFCONTROL_CONFIG` to its absolute path.\
Flask and the setup commands read that file.\
They look for `config.toml` in the project when the variable is unset.\
File settings take precedence over environment defaults.\
Restart Flask after editing the file.

Use HTTPS, a stable `[app].secret_key`, a public HTTPS `[app].public_url`, and `secure_cookie = true`.\
Fill in `[smtp]` to send reset links.\
Rate-limit sign-in and reset requests at the reverse proxy.

### Branding

A fresh clone uses the bundled placeholder images. To use the original branding, put these files in `instance/brand/` under the project root.

| File | Used for |
|---|---|
| `griff-logo.webp` | Fund mark in the sidebar and on the sign-in page |
| `university-of-york-white.svg` | University mark on the sign-in page |
| `griff-home-hero.webp` | Sign-in background |

Git ignores `instance/`. Move any file out of `instance/brand/` to switch that image back to its placeholder.

## Licence

Griffcontrol’s original code and bundled placeholder images are available under the [MIT License with Commons Clause v1.0](LICENSE).
Selling Griffcontrol or charging for a product or service whose value comes substantially from its functionality, including hosted access, requires separate written permission from Julien Mueller.
The bundled [Inter](griffcontrol/static/fonts/Inter-OFL.txt) and [Cormorant Garamond](griffcontrol/static/fonts/CormorantGaramond-OFL.txt) fonts use the SIL Open Font License.
