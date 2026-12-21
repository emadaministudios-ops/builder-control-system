# PostgreSQL orchestration storage

BCS keeps SQLite as its default local/development adapter. Set `BCS_DATABASE_URL`
to select the PostgreSQL adapter for the shared cloud API and connected workers.

## Supabase connection

For a persistent Render web service on an IPv4-only network, use the Supabase
**Session pooler** connection string from the project's Connect panel. The
session pooler uses port 5432. Do not use the transaction pooler for this
adapter: it sets a private schema search path for the lifetime of the database
session. Supabase's direct connection is also suitable when the host has IPv6.

Set these variables in Render's secret/environment settings:

- `BCS_DATABASE_URL`: full PostgreSQL session-pooler URL. Keep the password in
  Render's secret manager; never commit it or paste it into chat.
- `BCS_POSTGRES_SCHEMA=bcs`: private application schema (default).
- `BCS_DATABASE_SSLMODE=require`: encrypted database connection (default).

The adapter creates only the `bcs` schema and its BCS-owned tables. It revokes
schema access from PostgreSQL PUBLIC and does not add the schema to Supabase's
Data API exposed schemas. It does not alter `public`, Auth, Storage, or other
Supabase schemas. SQLite remains untouched on the Windows PC.

## Existing SQLite history migration

The primary Windows database is
`E:\Documents\BCS-Generated-Projects\bcs.sqlite3`. Before migration, make a
SQLite online backup and retain it locally and in the secondary backup
location. The migration utility is intentionally non-destructive:

1. Deploy the PostgreSQL-capable code and configure `BCS_DATABASE_URL`.
2. Start the API once so `PostgresOrchestrationStore` creates the private
   schema and tables.
3. Run `scripts/migrate_sqlite_to_postgres.py` against a verified backup copy,
   not the live SQLite file.
4. The script refuses to write if any destination BCS table is non-empty.
   It imports the 11 version-11 application tables in foreign-key order and
   verifies every table's row count inside one transaction.
5. Keep the original SQLite database and its backup until cloud reads and
   worker execution have been verified.

Example (run only after the Render database secret has been configured in a
trusted local process environment):

```powershell
$secureUrl = Read-Host 'Supabase session-pooler URL' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureUrl)
try { $env:BCS_DATABASE_URL = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
$env:BCS_DATABASE_SSLMODE = 'require'
$env:BCS_POSTGRES_SCHEMA = 'bcs'
python scripts/migrate_sqlite_to_postgres.py --source 'E:\Documents\BCS-Launcher\backups\BCS-pre-worker-20261221-1045\existing-databases\bcs.sqlite3'
```

The migration is not run automatically on API startup. An existing target
database is never overwritten by the migration script.
