# UAT Database Connection Details

## Connection Information

- **Host**: `sqlserver-express.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com`
- **Port**: `1433`
- **Database**: `DB_A4C38B_BrokerCalculator_import`
- **Username**: `admin`
- **Password**: `aspirines0981123`
- **Authentication**: SQL Server Authentication

## Connection String Format

```
DRIVER={ODBC Driver 17 for SQL Server};
SERVER=sqlserver-express.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com,1433;
DATABASE=DB_A4C38B_BrokerCalculator_import;
UID=admin;
PWD=aspirines0981123;
TrustServerCertificate=yes;
```

## Test Results

✅ **Connection Successful**

- **SQL Server Version**: Microsoft SQL Server 2022 (RTM-CU21)
- **Active Products**: 16
- **Active Plans**: 136
- **Networks**: 5 (MEDNET, MSH International, NAS, Neuron, MAXNET)

## Available Databases

The UAT server has the following databases:
- `brkcaldb`
- `brokerdbcal`
- `DB_A4C38B_BrokerCalculator` (empty)
- `DB_A4C38B_BrokerCalculator_import` ✅ **This one has the data**
- `master`
- `maxhealthdb`
- `model`
- `msdb`
- `rdsadmin`
- `tempdb`

## Configuration

To use UAT database in the application, set these environment variables:

```bash
SQL_SERVER_HOST=sqlserver-express.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com,1433
SQL_SERVER_DATABASE=DB_A4C38B_BrokerCalculator_import
SQL_SERVER_USERNAME=admin
SQL_SERVER_PASSWORD=aspirines0981123
SQL_SERVER_USE_WINDOWS_AUTH=False
```

Or create/update `.env` file:

```env
SQL_SERVER_HOST=sqlserver-express.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com,1433
SQL_SERVER_DATABASE=DB_A4C38B_BrokerCalculator_import
SQL_SERVER_USERNAME=admin
SQL_SERVER_PASSWORD=aspirines0981123
SQL_SERVER_USE_WINDOWS_AUTH=False
```

## Testing

Run the test script to verify connection:

```bash
python test_uat_db_simple.py
```

