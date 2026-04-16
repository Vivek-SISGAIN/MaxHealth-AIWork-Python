# # run_once_explore.py  (run this standalone, not part of your API)

# import json
# from sqlalchemy import create_engine, text
# import os
# from dotenv import load_dotenv

# DB_CONNECTION = (
#     "mssql+pyodbc://admin_prod:jkg23gkJgKGNbxD@"
#     "sql-express-prod.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com:1433/"
#     "DB_A4C38B_BrokerCalculator_prod"
#     "?driver=ODBC+Driver+17+for+SQL+Server"
# )
# load_dotenv()
# engine = create_engine(DB_CONNECTION)

# def explore():
#     with engine.connect() as conn:

#         print("\n" + "="*60)
#         print("1. ALL TABLES + ROW COUNTS")
#         print("="*60)
#         rows = conn.execute(text("""
#             SELECT 
#                 t.TABLE_NAME,
#                 p.rows AS TotalRows
#             FROM INFORMATION_SCHEMA.TABLES t
#             JOIN sys.partitions p 
#                 ON p.object_id = OBJECT_ID(t.TABLE_NAME)
#             WHERE t.TABLE_TYPE = 'BASE TABLE'
#               AND p.index_id IN (0, 1)
#             ORDER BY p.rows DESC
#         """)).fetchall()
#         for r in rows:
#             print(f"  {r.TABLE_NAME:<50} rows: {r.TotalRows}")

#         print("\n" + "="*60)
#         print("2. ALL VIEWS")
#         print("="*60)
#         rows = conn.execute(text("""
#             SELECT TABLE_NAME 
#             FROM INFORMATION_SCHEMA.VIEWS
#             ORDER BY TABLE_NAME
#         """)).fetchall()
#         for r in rows:
#             print(f"  {r.TABLE_NAME}")

#         print("\n" + "="*60)
#         print("3. FOREIGN KEY RELATIONSHIPS")
#         print("="*60)
#         rows = conn.execute(text("""
#             SELECT 
#                 tp.name AS ParentTable,
#                 cp.name AS ParentColumn,
#                 tr.name AS ReferencedTable,
#                 cr.name AS ReferencedColumn
#             FROM sys.foreign_keys fk
#             JOIN sys.tables tp ON fk.parent_object_id = tp.object_id
#             JOIN sys.tables tr ON fk.referenced_object_id = tr.object_id
#             JOIN sys.foreign_key_columns fkc 
#                 ON fk.object_id = fkc.constraint_object_id
#             JOIN sys.columns cp 
#                 ON fkc.parent_column_id = cp.column_id 
#                AND fkc.parent_object_id = cp.object_id
#             JOIN sys.columns cr 
#                 ON fkc.referenced_column_id = cr.column_id 
#                AND fkc.referenced_object_id = cr.object_id
#             ORDER BY tp.name
#         """)).fetchall()
#         for r in rows:
#             print(f"  {r.ParentTable}.{r.ParentColumn:<30} → {r.ReferencedTable}.{r.ReferencedColumn}")

#         print("\n" + "="*60)
#         print("4. LIKELY ENUM / LOOKUP TABLES (small tables)")
#         print("="*60)
#         rows = conn.execute(text("""
#             SELECT t.name, p.rows
#             FROM sys.tables t
#             JOIN sys.partitions p ON p.object_id = t.object_id
#             WHERE p.rows BETWEEN 1 AND 100
#               AND p.index_id IN (0, 1)
#             ORDER BY p.rows
#         """)).fetchall()
#         for r in rows:
#             print(f"  {r.name:<50} rows: {r.rows}")

#         print("\n" + "="*60)
#         print("5. ENUM TABLE VALUES (fetching actual data)")
#         print("="*60)
#         enum_tables = [r.name for r in rows]  # reuse from above
#         enum_data = {}
#         for tname in enum_tables:
#             try:
#                 data = conn.execute(
#                     text(f"SELECT TOP 20 * FROM [{tname}]")
#                 ).fetchall()
#                 values = [dict(r._mapping) for r in data]
#                 enum_data[tname] = values
#                 print(f"\n  [{tname}]")
#                 for v in values:
#                     print(f"    {v}")
#             except Exception as e:
#                 print(f"  [{tname}] — could not read: {e}")

#         print("\n" + "="*60)
#         print("6. COLUMNS THAT LOOK LIKE ENUM REFERENCES")
#         print("="*60)
#         rows = conn.execute(text("""
#             SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE
#             FROM INFORMATION_SCHEMA.COLUMNS
#             WHERE COLUMN_NAME LIKE '%TypeID'
#                OR COLUMN_NAME LIKE '%StatusID'
#                OR COLUMN_NAME LIKE '%MasterID'
#                OR COLUMN_NAME LIKE '%CategoryID'
#                OR COLUMN_NAME LIKE '%GroupID'
#             ORDER BY TABLE_NAME, COLUMN_NAME
#         """)).fetchall()
#         for r in rows:
#             print(f"  {r.TABLE_NAME}.{r.COLUMN_NAME} ({r.DATA_TYPE})")

#         # Save everything to a file for reference
#         with open("db_exploration.json", "w") as f:
#             json.dump({
#                 "enum_tables": enum_data,
#             }, f, indent=2, default=str)
#         print("\n\nFull enum data saved to db_exploration.json")

# if __name__ == "__main__":
#     explore()






# explore_postgres.py

import json
from sqlalchemy import create_engine, text
import os
from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv()

url = URL.create(
    drivername="postgresql+psycopg2",
    username=os.environ["PG_USER"],
    password=os.environ["PG_PASSWORD"],  # no manual encoding needed
    host=os.environ["PG_HOST"],
    port=5432,
    database=os.environ["PG_NAME"],
)
engine = create_engine(url)

def explore():
    with engine.connect() as conn:

        print("\n" + "="*60)
        print("1. ALL TABLES + ROW COUNTS")
        print("="*60)
        rows = conn.execute(text("""
            SELECT 
                t.table_name,
                (xpath('/row/cnt/text()', 
                    query_to_xml(
                        format('SELECT COUNT(*) AS cnt FROM %I', t.table_name), 
                        false, true, ''
                    )
                ))[1]::text::int AS total_rows
            FROM information_schema.tables t
            WHERE t.table_schema = 'public'
              AND t.table_type = 'BASE TABLE'
            ORDER BY total_rows DESC
        """)).fetchall()
        for r in rows:
            print(f"  {r[0]:<60} rows: {r[1]}")

        print("\n" + "="*60)
        print("2. ALL VIEWS")
        print("="*60)
        rows = conn.execute(text("""
            SELECT table_name
            FROM information_schema.views
            WHERE table_schema = 'public'
            ORDER BY table_name
        """)).fetchall()
        for r in rows:
            print(f"  {r[0]}")

        print("\n" + "="*60)
        print("3. FOREIGN KEY RELATIONSHIPS")
        print("="*60)
        rows = conn.execute(text("""
            SELECT
                kcu.table_name    AS parent_table,
                kcu.column_name   AS parent_column,
                ccu.table_name    AS ref_table,
                ccu.column_name   AS ref_column
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
                ON tc.constraint_name = kcu.constraint_name
               AND tc.table_schema    = kcu.table_schema
            JOIN information_schema.constraint_column_usage ccu
                ON tc.constraint_name = ccu.constraint_name
               AND tc.table_schema    = ccu.table_schema
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema = 'public'
            ORDER BY kcu.table_name
        """)).fetchall()
        for r in rows:
            print(f"  {r[0]}.{r[1]:<40} -> {r[2]}.{r[3]}")

        print("\n" + "="*60)
        print("4. NATIVE POSTGRES ENUM TYPES")
        print("="*60)
        rows = conn.execute(text("""
            SELECT 
                t.typname AS enum_name,
                string_agg(e.enumlabel, ', ' ORDER BY e.enumsortorder) AS values
            FROM pg_type t
            JOIN pg_enum e ON t.oid = e.enumtypid
            JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname = 'public'
            GROUP BY t.typname
            ORDER BY t.typname
        """)).fetchall()
        if rows:
            for r in rows:
                print(f"  {r[0]}: {r[1]}")
        else:
            print("  No native enum types found (likely using integer enums)")

        print("\n" + "="*60)
        print("5. COLUMNS THAT LOOK LIKE ENUM REFERENCES")
        print("="*60)
        rows = conn.execute(text("""
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND (
                column_name ILIKE '%typeid'
                OR column_name ILIKE '%statusid'
                OR column_name ILIKE '%masterid'
                OR column_name ILIKE '%categoryid'
                OR column_name ILIKE '%groupid'
                OR column_name ILIKE '%type'
                OR column_name ILIKE '%status'
                OR column_name ILIKE '%category'
              )
              AND table_name IN (
                'HealthInsuranceQuotationCase',
                'HealthInsuranceQuotationBookingMemberData',
                'HealthInsuranceQuotationBookingDetails',
                'HealthInsuranceMoiDetails',
                'HealthInsurancePolicyMember',
                'HealthInsuranceQuotationDocument',
                'HealthInsuranceBindingLetter',
                'HealthInsuranceHaadVerification',
                'HealthInsuranceHaadFine'
              )
            ORDER BY table_name, column_name
        """)).fetchall()
        for r in rows:
            print(f"  {r[0]}.{r[1]} ({r[2]})")

        print("\n" + "="*60)
        print("6. SMALL TABLES (likely enum/lookup tables, rows <= 100)")
        print("="*60)
        # Get all small tables safely
        all_tables = conn.execute(text("""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_type = 'BASE TABLE'
        """)).fetchall()

        small_tables = []
        for (tname,) in all_tables:
            try:
                count = conn.execute(
                    text(f'SELECT COUNT(*) FROM "{tname}"')
                ).scalar()
                if count <= 100:
                    small_tables.append((tname, count))
            except Exception:
                pass

        small_tables.sort(key=lambda x: x[1])
        for tname, count in small_tables:
            print(f"  {tname:<60} rows: {count}")

        print("\n" + "="*60)
        print("7. ACTUAL DATA FROM SMALL LOOKUP TABLES")
        print("="*60)
        enum_data = {}
        for tname, count in small_tables:
            try:
                data = conn.execute(
                    text(f'SELECT * FROM "{tname}" LIMIT 20')
                ).fetchall()
                cols = conn.execute(
                    text(f'SELECT * FROM "{tname}" LIMIT 0')
                ).keys()
                values = [dict(zip(cols, row)) for row in data]
                enum_data[tname] = values
                print(f"\n  [{tname}]  ({count} rows)")
                for v in values:
                    print(f"    {v}")
            except Exception as e:
                print(f"  [{tname}] -- could not read: {e}")

        print("\n" + "="*60)
        print("8. DISTINCT VALUES OF ENUM-LIKE INTEGER COLUMNS")
        print("    (shows what integers actually mean in context)")
        print("="*60)
        portal_tables = [
            "HealthInsuranceQuotationCase",
            "HealthInsuranceQuotationBookingMemberData",
            "HealthInsuranceQuotationBookingDetails",
            "HealthInsuranceMoiDetails",
            "HealthInsurancePolicyMember",
            "HealthInsuranceQuotationDocument",
            "HealthInsuranceBindingLetter",
            "HealthInsuranceHaadVerification",
            "HealthInsuranceHaadFine",
        ]
        for tname in portal_tables:
            # Find integer/smallint columns that look like enums
            cols = conn.execute(text(f"""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = '{tname}'
                  AND data_type IN ('integer', 'smallint', 'numeric')
                  AND (
                    column_name ILIKE '%type%'
                    OR column_name ILIKE '%status%'
                    OR column_name ILIKE '%category%'
                    OR column_name ILIKE '%stage%'
                    OR column_name ILIKE '%state%'
                    OR column_name ILIKE '%flag%'
                    OR column_name ILIKE '%mode%'
                  )
            """)).fetchall()

            if not cols:
                continue

            print(f"\n  [{tname}]")
            for (col,) in cols:
                try:
                    distinct = conn.execute(text(f"""
                        SELECT DISTINCT "{col}", COUNT(*) as cnt
                        FROM "{tname}"
                        GROUP BY "{col}"
                        ORDER BY "{col}"
                        LIMIT 20
                    """)).fetchall()
                    vals = ", ".join(f"{r[0]}({r[1]})" for r in distinct)
                    print(f"    {col}: [{vals}]")
                except Exception:
                    pass

        # Save enum data to file
        with open("postgres_exploration.json", "w") as f:
            json.dump({"small_tables": enum_data}, f, indent=2, default=str)
        print("\n\nSmall table data saved to postgres_exploration.json")

if __name__ == "__main__":
    explore()