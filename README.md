# slurm-quota

<!-- mdformat-toc start --slug=github --maxlevel=6 --minlevel=2 -->

- [Objective](#objective)
- [Features](#features)
- [Architecture](#architecture)
  - [Overview](#overview)
  - [Job submission plugin](#job-submission-plugin)
  - [Job charging](#job-charging)
  - [SQLite database](#sqlite-database)
  - [REST API](#rest-api)
    - [Authentication](#authentication)
    - [Roles](#roles)
    - [Token scopes](#token-scopes)
    - [Routes](#routes)
    - [CLI client](#cli-client)
  - [Web application](#web-application)
  - [GPU load factors](#gpu-load-factors)
- [Installation](#installation)
  - [Controller node](#controller-node)
  - [Compute and login nodes](#compute-and-login-nodes)
  - [Web dashboard](#web-dashboard)
- [Usage](#usage)
  - [`slurm-quota` Command](#slurm-quota-command)
    - [REST API URL](#rest-api-url)
    - [JWT token](#jwt-token)
    - [Subcommands](#subcommands)
  - [`slurm-quota-serve` Command](#slurm-quota-serve-command)
  - [`slurm-quota-token` Command](#slurm-quota-token-command)
  - [`slurm-quota-web` Command](#slurm-quota-web-command)
  - [`slurm-quota-prune` Command](#slurm-quota-prune-command)
  - [`slurm-quota-sync` Command](#slurm-quota-sync-command)
  - [`slurm-quota-reallocate` Command](#slurm-quota-reallocate-command)
- [Upgrade](#upgrade)
- [Development](#development)
  - [Tests](#tests)
- [Acknowledgements](#acknowledgements)
- [License](#license)

<!-- mdformat-toc end -->

## Objective<a name="objective"></a>

The objective of this solution is to assign CPU and GPU minute quotas to users and accounts on Slurm clusters, and to
block Slurm job submissions and modifications when these quotas are reached.

![Screenshot of slurm-quota in action](assets/slurm-quota_screenshots.png)

The solution takes into account the time preallocated to jobs that are not yet completed. These jobs must be accounted
for to prevent users/accounts from submitting jobs in parallel that, when added together, could exceed the quota once
they are accounted for upon completion. By controlling the sum of "consumed + preallocated" at both the user and account
levels, we ensure that reserved but not yet used capacity is properly accounted for and that the system is not
over-committed.

## Features<a name="features"></a>

- CPU and GPU minute quotas per user and Slurm account
- Submission blocking when consumed + preallocated exceeds quota
- Default quotas applied automatically when a user or account is first created
- GPU load factors to weight billed GPU minutes by hardware type (e.g. count H100 usage at half rate)
- Native Slurm integration via `job_submit` and job completion plugins
- REST API with LDAP login and role-based authorization
- User CLI for statistics, quota management and role management
- Web dashboard with inline quota/consumption editing

## Architecture<a name="architecture"></a>

### Overview<a name="overview"></a>

The solution is built around a SQLite database. This database is used by 2 programs:

- `job_submit.lua`, a Lua script designed to be used as a Slurm submission plugin.
- `slurm-quota`, a Python application shipped as several executables for Slurm integration, administration, and user
  access.

The Python side provides these executables:

| Executable                   | Purpose                                                                                                                                                      |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `slurm-quota-serve`          | HTTP/JSON REST API on the controller; reads and updates quota data, enforces authentication and role-based authorization.                                    |
| `slurm-quota`                | CLI for users and administrators that acts as client of REST API to get statistics, manage quotas and roles.                                                 |
| `slurm-quota-charge`         | Credits actual CPU/GPU consumption when a job completes or is cancelled; removes the matching preallocation. Invoked by Slurm through job completion plugin. |
| `slurm-quota-web` (optional) | Web dashboard; same role as the CLI for viewing and editing data, implemented as a browser front-end to REST API.                                            |

Interactions between components is illustrated in this diagram:

```mermaid
flowchart TB
  subgraph callers [Callers]
    SlurmSubmit["Slurm job submit plugin"]
    SlurmComplete["Slurm job completion plugin"]
    UserAdmin["Users and administrators"]
  end

  subgraph slurmIntegration [Slurm integration]
    JobSubmit["job_submit.lua"]
    ChargeWrapper["slurm-quota-charge-wrapper"]
  end

  subgraph executables [slurm-quota executables]
    Serve["slurm-quota-serve"]
    CLI["slurm-quota CLI"]
    Charge["slurm-quota-charge"]
    Web["slurm-quota-web\n(optional)"]
  end

  DB[("SQLite database")]

  SlurmSubmit --> JobSubmit
  SlurmComplete --> ChargeWrapper
  JobSubmit -->|"check quota, preallocate"| DB
  ChargeWrapper --> Charge
  Charge -->|"credit consumption, remove prealloc"| DB
  UserAdmin --> CLI
  UserAdmin -.-> Web
  CLI -->|"HTTP REST + JWT"| Serve
  Web -.->|"HTTP REST + JWT"| Serve
  Serve -->|"read and update quotas"| DB
```

At runtime, Slurm drives the quota lifecycle on the controller: `job_submit.lua` checks quotas and records
preallocations in the database at submit/modify time, then `slurm-quota-charge` reconciles consumption when jobs finish.
The `slurm-quota` CLI (and optional `slurm-quota-web` dashboard) go through HTTP REST API served by `slurm-quota-serve`,
which centralizes access control and keeps a single interface to the database for queries and administrative changes.

### Job submission plugin<a name="job-submission-plugin"></a>

When the Lua submission plugin is enabled in the Slurm configuration (`JobSubmitPlugins=lua`), the `job_submit.lua`
script is automatically called during each job submission or modification (`sbatch`, `srun`, `scontrol`, etc.) to
validate the request before it is accepted into the system. The script can thus apply custom rules (such as quota
control for example) and reject jobs that do not comply with the defined policies.

Slurm-quota provides a `job_submit.lua` script that calculates the requested CPU seconds from `num_tasks × time_limit`.
It also calculates the requested GPU seconds (rounded up) from the GPU resources specified in the job's TRES fields
(`tres_per_job`, `tres_per_task`, `tres_per_node`, `tres_per_socket`), taking into account the load factors configured
by GPU type. It then checks if a numeric quota is set in the database (`quota_cpu_minutes != -1` for CPU,
`quota_gpu_minutes != -1` for GPU). The plugin compares the calculated CPU and GPU seconds for the job to the available
share, defined as the quota minus the sum of "already consumed" and "already preallocated". This check is performed for
both the user and the account, for both CPU and GPU. If the request exceeds any of the available shares (CPU or GPU),
the submission or modification is refused, with an explicit message to the user.

When a job is submitted without time limit, the Lua script uses the time limit Slurm sets to the job: the `DefaultTime`
of its partition, or its `MaxTime` when `DefaultTime` is not set. An unlimited time limit is bounded by the `MaxTime` of
the partition. When the job is submitted to several partitions, the highest time limit is retained. When the time limit
of the job remains unlimited, because its partition has neither `DefaultTime` nor `MaxTime`, the job is refused if any
of its user and account quotas is limited (GPU quotas being considered only when GPUs are requested), and accepted
without preallocation otherwise.

Before checking quotas, the Lua script checks that the user is associated with the account of the job in Slurm, based on
the Slurm associations cached in the database by [`slurm-quota-sync`](#slurm-quota-sync-command). Jobs submitted or
modified with an account the user is not associated with, for example a mistyped account, are refused before anything is
recorded in the database. Associations must be synchronized before the script is enabled in Slurm, otherwise all jobs
are refused. The check can be disabled by setting `CHECK_ASSOCIATIONS = false` at the top of the script.

When a job submission is accepted, the Lua script creates a corresponding preallocation in the `jobs_preallocations`
table and associates this preallocation with a generated unique UUID identifier, the Slurm `username`, and the Slurm
`account`. In case of an accepted job modification, the Lua script updates the preallocation assigned to the job in the
database.

The Lua script generates a UUID at submission time to uniquely identify jobs and to be able to track the preallocated
time until their completion. The job ID unfortunately cannot be used for this purpose because it is not yet available at
the time of the `job_submit` callback (Slurm assigns a job ID later only if the job is accepted by the `job_submit.lua`
script). The generated UUID identifier is stored in the job's `admin_comment` field, so it can be retrieved by the
solution to reassociate the preallocation with the job during other steps.

### Job charging<a name="job-charging"></a>

When the job completion plugin is enabled in the Slurm configuration (`JobCompType=script`), Slurm executes a configured
script on the controller every time a job completes or is cancelled. This hook allows external logic to run after jobs
leave the queue (for example to record resource usage or update accounting data).

Slurm-quota provides the `slurm-quota-charge-wrapper` script for this purpose
(`JobCompLoc=/etc/slurm/slurm-quota-charge-wrapper`). The wrapper invokes the `slurm-quota-charge` command. The wrapper
is used for 2 reasons:

- Slurm does not allow directly specifying arguments to the command executed by the _script_ completion plugin. The
  wrapper allows this limitation to be bypassed.
- Slurm systematically redirects JobComp script output to `/dev/null`. By using the wrapper as an intermediate layer, it
  is possible to redirect the output of the `slurm-quota-charge` command to a dedicated log file
  (`/var/log/slurm/charge/slurm-quota-charge.log`) to ensure that all processing information and any errors are
  preserved to trace operations.

Upon job completion, the `slurm-quota-charge` command retrieves the UUID from `admin_comment` and the allocated GPU
resources from `AllocTRES` (via `sacct`). It calculates the effective consumption in CPU seconds according to
`PROCS × (END − START)` and in GPU seconds according to the allocated GPUs, their type, and the configured load factors.
It credits these consumptions to the user/account pair of the job, and deletes the corresponding preallocation in the
database. User and account consumptions are the sums over their pairs. This step ensures that the difference between
"reserved" and "actually used" is correctly reconciled for both dimensions (CPU and GPU).

Additionally, a logrotate configuration file is provided (`slurm-quota-charge.logrotate`) to prevent the log file fed by
the `slurm-quota-charge-wrapper` wrapper from growing too large over time.

### SQLite database<a name="sqlite-database"></a>

The SQLite database contains these tables:

- `users`: user names and assigned quotas.
- `accounts`: Slurm account names and assigned quotas.
- `user_account_consumption`: consumed CPU and GPU seconds per user/account pair. After an upgrade from version 3,
  legacy consumption is held by temporary pairs with an `(unattributed)` user and account until
  [`slurm-quota-reallocate`](#slurm-quota-reallocate-command) is run.
- `jobs_preallocations`: CPU and GPU seconds preallocated to non-completed jobs, with `job_uuid`, `username`, and
  `account`.
- `gpu_factors`: load factors by GPU type for billed GPU minute calculation.
- `settings`: key/value configuration (default CPU and GPU quotas applied when a user or account is auto-created).
- `operators`: usernames granted the operator role.
- `managers`: usernames granted the manager role.
- `manager_accounts`: Slurm accounts assigned to each manager.

We record the amount of preallocated time per job rather than a global value per user to allow fine-grained updates
during modifications (increase or decrease of `time_limit`/`num_tasks`), targeted deletion of the preallocation upon
completion, and robust cleanup of orphans. A global value would hide the detail per job and significantly complicate
adjustments and cancellations, with an increased risk of inconsistencies.

The SQLite database file must have the system user `slurm` as owner, with mode `0644` to restrict modification
permission to the `slurm` user (used by `slurmctld` for the Lua script, the jobcomp script, and `slurm-quota-serve`) and
to administrators with the `root` account. Other users only have read-only access to the database. `slurm-quota-charge`
and `slurm-quota-serve` automatically create the database when it is missing (on first charge run or HTTP API service
start), setting the correct permissions on the file. SQLite WAL (Write-Ahead Logging) mode is enabled automatically to
reduce lock contention between concurrent writers.

### REST API<a name="rest-api"></a>

The `slurm-quota-serve` command starts a HTTP/JSON server designed to work with systemd "socket activation". It must run
as the `slurm` system user and creates the SQLite database on first start if it does not exist yet. A
`slurm-quota.socket` socket unit listens on TCP port 9911 and launches the `slurm-quota.service` service on demand upon
the first connection. The server can automatically stops after a configurable period of inactivity (10 minutes by
default).

#### Authentication<a name="authentication"></a>

Protected REST API routes require a Bearer JWT in the `Authorization` header provided by the client. Slurm-quota can
issue JWT tokens to clients with two authentication methods:

- **LDAP** — Users authenticate with their LDAP credentials.
- **JWT** — Administrators manually issue tokens offline with `slurm-quota-token`.

Authentication method is configured in `/etc/slurm-quota/serve.ini`. In `[authentication]` section, set `method=ldap` or
`method=jwt`.

In both cases, issued JWT tokens are signed with a key that is created automatically at `/var/lib/slurm-quota/jwt.key`
on first API start (override in `[jwt]` if needed).

#### Roles<a name="roles"></a>

REST API routes are protected by an authorization policy based on four roles:

- **user** — Can view only their own consumption stats (including Slurm accounts they belong to).
- **manager** — Has all **user** visibility (own consumption stats and Slurm accounts they belong to), plus statistics
  for assigned Slurm accounts and users who belong to those accounts. Each user appears once in stats even when they
  belong to multiple managed accounts.
- **operator** — Can view all statistics and manage quotas, consumption, default quotas, and GPU factors.
- **admin** — Can view all statistics, manage quotas, consumption, default quotas, and GPU factors. Can grant or revoke
  operator and manager roles and assign accounts to managers (via `slurm-quota role` CLI or the web dashboard **Manage
  roles** page).

The **user** role is the default for any other authenticated user and is not persisted.

The **operator** and **manager** roles are granted or revoked by admins through the `slurm-quota role` CLI or the web
interface; assignments are stored in the SQLite database. For managers, admins also assign which Slurm accounts they may
view.

The **admin** users are listed in `[authorization] admins` in `serve.ini` at install time, they are not stored in the
database.

#### Token scopes<a name="token-scopes"></a>

REST API routes require a scope. The scopes of a token are the scopes available for the current role of its owner,
restricted to the scopes carried by the token, if any:

| Scope                | Access                                                                  | Roles                   |
| -------------------- | ----------------------------------------------------------------------- | ----------------------- |
| `stats:read:own`     | Read own statistics                                                     | all                     |
| `stats:read:managed` | Read own statistics and statistics of assigned accounts and their users | **manager**             |
| `stats:read:all`     | Read statistics of all users and accounts                               | **operator**, **admin** |
| `quotas:read`        | Read default quotas and GPU factors                                     | **operator**, **admin** |
| `quotas:write`       | Set quotas, default quotas and GPU factors, adjust consumption          | **operator**, **admin** |
| `comments:write`     | Set comments of users and accounts                                      | **operator**, **admin** |
| `roles:read`         | Read users roles and managers accounts                                  | **admin**               |
| `roles:write`        | Grant and revoke users roles and managers accounts                      | **admin**               |

The stats scope with the highest visibility among the scopes of a token selects the statistics returned by `GET /stats`,
as described for roles above. For example, an operator can restrict a token to their own statistics with
`stats:read:own`. `GET /me` is available with any valid token.

Two kinds of tokens exist:

- **User tokens**, obtained with `POST /login` or issued by `slurm-quota-token`, carry no scopes. Their scopes are the
  scopes of the current role of their owner, they follow role changes immediately. They are valid for `[jwt] duration`
  days (7 by default).
- **Application tokens**, created by users for scripts and integrations, carry only the scopes selected by their owner
  among the scopes available for their role. They are valid longer, for `[jwt] app_duration` days by default (90) and at
  most `[jwt] app_max_duration` days (365). They are recorded in the database, so they can be listed and revoked before
  they expire, and they cannot be used to manage application tokens.

The role of the owner is checked on every request for both kinds of tokens: application tokens lose access to the routes
of a revoked role, even if they carry their scopes, and do not get access to the routes of a granted role.

See [docs/application-tokens.md](docs/application-tokens.md) for application tokens usage.

#### Routes<a name="routes"></a>

Following routes are served by REST API:

| Route                                                  | Purpose                                                                           | Role                                                                                        | Scope                                                      |
| ------------------------------------------------------ | --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `GET /health`                                          | Service health check                                                              | none                                                                                        | none                                                       |
| `POST /login`                                          | Authenticate with LDAP and obtain a JWT                                           | none                                                                                        | none                                                       |
| `GET /me`                                              | Return the current username and role (includes assigned accounts for **manager**) | any authenticated user                                                                      | none                                                       |
| `GET /stats`                                           | Return consumption, preallocation, and quota statistics                           | **user** (own stats), **manager** (user stats + assigned accounts), **operator**, **admin** | `stats:read:own`, `stats:read:managed` or `stats:read:all` |
| `GET /roles`                                           | List all users with their roles                                                   | **admin**                                                                                   | `roles:read`                                               |
| `PUT /roles/operators/<username>`                      | Grant operator role                                                               | **admin**                                                                                   | `roles:write`                                              |
| `DELETE /roles/operators/<username>`                   | Revoke operator role                                                              | **admin**                                                                                   | `roles:write`                                              |
| `PUT /roles/managers/<username>`                       | Grant manager role                                                                | **admin**                                                                                   | `roles:write`                                              |
| `DELETE /roles/managers/<username>`                    | Revoke manager role                                                               | **admin**                                                                                   | `roles:write`                                              |
| `GET /roles/managers/<username>/accounts`              | List accounts assigned to a manager                                               | **admin**                                                                                   | `roles:read`                                               |
| `PUT /roles/managers/<username>/accounts/<account>`    | Assign an account to a manager                                                    | **admin**                                                                                   | `roles:write`                                              |
| `DELETE /roles/managers/<username>/accounts/<account>` | Remove an account from a manager                                                  | **admin**                                                                                   | `roles:write`                                              |
| `GET /quotas/defaults`                                 | Read default quotas applied to newly auto-created users/accounts                  | **operator**, **admin**                                                                     | `quotas:read`                                              |
| `PUT /quotas/defaults`                                 | Update default quotas for newly auto-created users/accounts                       | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PUT /quotas/users/<username>/cpu`                     | Set CPU quota for a user                                                          | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PUT /quotas/users/<username>/gpu`                     | Set GPU quota for a user                                                          | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PUT /quotas/accounts/<account>/cpu`                   | Set CPU quota for an account                                                      | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PUT /quotas/accounts/<account>/gpu`                   | Set GPU quota for an account                                                      | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PATCH /quotas/users/<username>/cpu`                   | Adjust CPU quota of a user by a delta                                             | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PATCH /quotas/users/<username>/gpu`                   | Adjust GPU quota of a user by a delta                                             | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PATCH /quotas/accounts/<account>/cpu`                 | Adjust CPU quota of an account by a delta                                         | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PATCH /quotas/accounts/<account>/gpu`                 | Adjust GPU quota of an account by a delta                                         | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PUT /comments/users/<username>`                       | Set or clear the comment of a user                                                | **operator**, **admin**                                                                     | `comments:write`                                           |
| `PUT /comments/accounts/<account>`                     | Set or clear the comment of an account                                            | **operator**, **admin**                                                                     | `comments:write`                                           |
| `PATCH /consumption/<username>/<account>/cpu`          | Adjust consumed CPU time of a user on an account                                  | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `PATCH /consumption/<username>/<account>/gpu`          | Adjust consumed GPU time of a user on an account                                  | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `GET /factors/gpu`                                     | List GPU load factors                                                             | **operator**, **admin**                                                                     | `quotas:read`                                              |
| `PUT /factors/gpu/<gpu_type>`                          | Set load factor for a GPU type                                                    | **operator**, **admin**                                                                     | `quotas:write`                                             |
| `POST /tokens`                                         | Create an application token                                                       | any authenticated user (user token only)                                                    | none                                                       |
| `GET /tokens`                                          | List own application tokens (`username` or `all` for **admin**)                   | any authenticated user (user token only)                                                    | none                                                       |
| `DELETE /tokens/<id>`                                  | Revoke an application token                                                       | owner or **admin** (user token only)                                                        | none                                                       |

`GET /stats` returns a JSON object of the form `{ users: [...], accounts: [...] }`. Optional query parameters filter
responses: `username` limits users and accounts to that user's Slurm associations (e.g. `/stats?username=alice`), while
`account` returns only the requested account in the `accounts` array (e.g. `/stats?account=hpc`). Each entry reports
consumed and preallocated times in seconds (`total_consumed_cpu_seconds`, `total_preallocated_cpu_seconds` and their GPU
counterparts), quotas in minutes (`quota_cpu_minutes`, `quota_gpu_minutes`, `-1` means unlimited), the free text
`comment` of the user or account (`null` when not defined) and `comment_updated_at`, the date of its last modification
in epoch seconds (`null` without comment, or for comments set before this date was recorded). Comments are internal
notes returned with the `stats:read:all` scope of **admin** and **operator** only, unless `public_comments=true` is set
in `[authorization]` section of `serve.ini`. Otherwise, `comment` and `comment_updated_at` are `null`. The boolean
`comments_visible` field of the object tells whether comments are returned.

With `breakdown=true` (e.g. `/stats?username=alice&breakdown=true`), the object also contains a `breakdown` array with
the consumption of each user on each account: `username`, `account`, `consumed_cpu_seconds`, `consumed_gpu_seconds` and
`last_updated`. It lists the user's consumption on each account with `username`, each user's consumption on the account
with `account`, and all of them without filter. Users only get their own consumption, managers their own consumption and
the consumption of their assigned accounts, operators and admins everything. The breakdown is informational, quotas
remain defined for users and accounts.

> [!NOTE]
> The `username` and `account` query parameters are mutually exclusive.

Quota routes accept `{"quota_minutes": <int>}` (`-1` means unlimited), with an optional single-line
`{"reason": "<string>"}`. Default quota routes accept a partial object with any of `user_cpu_minutes`,
`user_gpu_minutes`, `account_cpu_minutes`, `account_gpu_minutes` (`-1` means unlimited); defaults apply only to newly
auto-created users and accounts. Consumption routes accept `{"delta_seconds": <signed int>}` and return
`{"total_consumed_seconds": <int>}`, with an optional single-line `{"reason": "<string>"}`. GPU factor routes return
`{"default_factor": <float>, "factors": {<gpu_type>: <float>, ...}}` or accept `{"factor": <positive float>}`.

The reason of quota and consumption routes is appended to the comment of the user or account, after a `|` separator when
a comment is already defined. Consumption routes append the reason to the comment of the user, or to the comment of the
account with `{"append_reason": "account"}`. Add `{"append_reason": false}` to record the reason in audit logs only.
Saving the reason in comments does not require the `comments:write` scope. Comment routes accept
`{"comment": "<string>"}`, a single line of at most 1000 characters; `null` or an empty string removes the comment. The
user or account is created with default quotas when missing.

`POST /tokens` accepts `{"name": <string>, "scopes": [<scope>, ...]}` with an optional `{"duration": <days>}` and
returns the token description with the `token` itself, which is never returned again. `GET /tokens` returns
`{"tokens": [...]}`. Token descriptions contain `id`, `username`, `name`, `scopes`, `created_at`, `expires_at` and
`revoked_at` (epoch seconds) and `status` (`active`, `expired` or `revoked`).

#### CLI client<a name="cli-client"></a>

The `slurm-quota` CLI calls the REST API. It offers the following commands:

| Command              | Purpose                                                                                                               | Role                                                       |
| -------------------- | --------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `login`              | Authenticate with LDAP and obtain a JWT                                                                               | _all_                                                      |
| `token`              | Show current API token information, `--save` persists `SLURM_QUOTA_TOKEN`; create, list and revoke application tokens | _all_                                                      |
| `stats`              | Display consumption, preallocation, and quota statistics                                                              | **user** (own stats), **manager**, **operator**, **admin** |
| `role`               | Show or manage REST API user roles                                                                                    | show: any authenticated user; manage: **admin**            |
| `user-quota`         | Set CPU quota for a user                                                                                              | **operator**, **admin**                                    |
| `user-gpu-quota`     | Set GPU quota for a user                                                                                              | **operator**, **admin**                                    |
| `account-quota`      | Set CPU quota for an account                                                                                          | **operator**, **admin**                                    |
| `account-gpu-quota`  | Set GPU quota for an account                                                                                          | **operator**, **admin**                                    |
| `default-quotas`     | Show default quotas applied to newly auto-created users/accounts                                                      | **operator**, **admin**                                    |
| `set-default-quotas` | Set default quotas for newly auto-created users/accounts                                                              | **operator**, **admin**                                    |
| `adjust`             | Adjust consumption of a user on an account, or quota of a user or account, by a delta                                 | **operator**, **admin**                                    |
| `gpu-factors`        | Show configured GPU load factors                                                                                      | **operator**, **admin**                                    |
| `set-gpu-factor`     | Set load factor for a GPU type                                                                                        | **operator**, **admin**                                    |

> [!NOTE]
> See the [`slurm-quota` command](#slurm-quota-command) section under [Usage](#usage) for authentication, examples, and
> options.

### Web application<a name="web-application"></a>

The optional `slurm-quota-web` application is a web dashboard that retrieves statistics from the HTTP API (`GET /stats`)
and renders them as HTML tables and quota usage bars.

When `authentication.method=ldap`, the dashboard presents a login page and stores each user's API JWT in a signed,
HttpOnly session cookie. Alternatively, set `SLURM_QUOTA_TOKEN` in the web server environment to authenticate API calls
with a service token (no per-user login).

Users with the **user** role see only their own stats; managers have the same personal visibility plus stats for their
assigned accounts; operators and admins see all data. Stats are displayed in minutes by default, or in hours or seconds
with the units selector. User rows can be expanded to show the user's consumption on each account, and account rows to
show each user's consumption on the account. Operators and admins can edit quotas and adjust consumption inline on the
dashboard, quotas being set to a value or changed by a delta in minutes or hours, and consumption adjustments being
entered in minutes or seconds for a user on an account. Admins can open **Manage roles** to list all users with their
role, grant or revoke operator and manager access, and assign accounts to managers.

It can run standalone with Flask's built-in HTTP server for local testing, or be launched by a production-ready HTTP
server (for example Apache with mod_wsgi) as a WSGI application. See [Installation](#web-dashboard) for deployment
steps.

### GPU load factors<a name="gpu-load-factors"></a>

GPU load factors are multiplicative coefficients applied when converting GPU usage into billed GPU minutes. They let
administrators weight consumption by hardware type, reflecting different capacity or cost across GPU models. Factors are
stored in the `gpu_factors` table and used by `job_submit.lua` (preallocation at submit/modify time) and
`slurm-quota-charge` (consumption at job completion).

For example, assigning a factor of `0.5` to H100 GPUs counts 10 minutes of usage as 5 billed GPU minutes. The default
factor is `1.0` when no specific factor is configured for a GPU type. Operators and admins can view and update factors
with the `gpu-factors` and `set-gpu-factor` CLI commands.

## Installation<a name="installation"></a>

RPM packages are published for **Enterprise Linux 9** (RHEL 9, Rocky Linux 9, AlmaLinux 9, CentOS Stream 9, and similar)
in the [Rackslab packages](https://pkgs.rackslab.io/rpm/) repository. This guide uses LDAP authentication on the REST
API.

> [!NOTE]
> For JWT-only authentication, see [docs/authentication-jwt.md](docs/authentication-jwt.md). For installation from
> sources, see [docs/installation-manual.md](docs/installation-manual.md).

1. Install the Rackslab repository keyring:

```bash
sudo curl https://pkgs.rackslab.io/keyring.asc --output /etc/pki/rpm-gpg/RPM-GPG-KEY-Rackslab
```

2. Create `/etc/yum.repos.d/rackslab.repo` with this content:

```ini
[rackslab]
name=Rackslab
baseurl=https://pkgs.rackslab.io/rpm/el9/main/$basearch/
gpgcheck=1
gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-Rackslab
```

The following packages are available:

- `slurm-quota`: common files for all nodes (CLI, manpage, bash completion)
- `slurm-quota-controller`: controller-only files (`job_submit.lua`, wrapper, systemd units, logrotate, migration
  script)
- `slurm-quota-web`: optional web application with HTML dashboard

### Controller node<a name="controller-node"></a>

1. Install controller and common packages:

```bash
sudo dnf install slurm-quota slurm-quota-controller
```

2. Start and enable the socket-activated API service:

```bash
sudo systemctl enable --now slurm-quota.socket
```

3. Synchronize Slurm associations in the database and enable their periodic synchronization. `slurmdbd` must be running
   for `sacctmgr` queries:

```bash
sudo systemctl start slurm-quota-sync.service
sudo systemctl enable --now slurm-quota-sync.timer
```

> [!IMPORTANT]
> The first synchronization must succeed before `job_submit.lua` is enabled in the next step, otherwise all jobs are
> refused. `systemctl start` fails when the synchronization fails, check its logs with
> `journalctl -u slurm-quota-sync.service`.

4. Configure Slurm plugins in `slurm.conf`:

Edit the Slurm configuration to set up these parameters:

```ini
JobCompType=jobcomp/script
JobCompLoc=/etc/slurm/slurm-quota-charge-wrapper
JobSubmitPlugins=lua
AccountingStorageTRES=gres/gpu:<type1>,gres/gpu:<type2>
```

The `AccountingStorageTRES` parameter enables recording of complementary resource allocations (e.g., GPU, licenses) in
addition to generic resources (e.g., nodes, cores, memory) in the Slurm accounting database. It is necessary to enable
tracking of all GPU types in the cluster so that the `slurm-quota-charge` command can determine the GPUs allocated to
completed jobs and account for the time consumed on these GPUs.

5. Configure REST API authentication and HTTPS

Authentication is required for `GET /stats`. Edit `/etc/slurm-quota/serve.ini`. In production, enable native HTTPS on
the API so tokens and LDAP credentials are not sent in cleartext over the cluster network:

```ini
[authentication]
method=ldap

[ldap]
uri=ldap://ldap.example.org
user_base=ou=people,dc=example,dc=org
group_base=ou=groups,dc=example,dc=org

[authorization]
admins=
  admin-user

[tls]
enabled=true
cert=/etc/slurm-quota/tls/cert.pem
key=/etc/slurm-quota/tls/key.pem
```

Install the server certificate and private key where the `slurm` user can read them (for example under
`/etc/slurm-quota/tls/`). Restrict the key to group `slurm` with mode `0640`. If these paths are outside directories
already listed in `ReadOnlyPaths=` in `slurm-quota.service`, extend that unit accordingly.

> [!NOTE]
> As an alternative to native TLS in `serve.ini`, you can terminate HTTPS at a reverse proxy (for example nginx, Apache,
> or stunnel) in front of `slurm-quota-serve` and leave the API on plain HTTP on a trusted local address (for example
> `http://127.0.0.1:9911/`). Clients and the web dashboard then use the proxy's `https://` URL in `SLURM_QUOTA_URL`.

With `method=ldap`, the service exposes `POST /login` and issues JWT tokens after LDAP bind. The JWT signing key is
created automatically at `/var/lib/slurm-quota/jwt.key` on first start (override in `[jwt]` if needed). Additional LDAP
options (`bind_dn`, `restricted_groups`, TLS to the directory, and so on) are documented in
`/usr/share/slurm-quota/conf/serve.yml`.

List bootstrap admin usernames under `[authorization] admins`. These users can list all roles and grant or revoke
manager access. They can also list and revoke application tokens of all users, unless `admins_manage_tokens=false` is
set in `[authorization]`.

Comments of users and accounts are visible to admins and operators only. Set `public_comments=true` in `[authorization]`
to also show them to users and managers, for the users and accounts they can see in statistics.

Restart the API service after changing `serve.ini`:

```bash
sudo systemctl restart slurm-quota.socket
```

### Compute and login nodes<a name="compute-and-login-nodes"></a>

1. Install the common package:

```bash
sudo dnf install slurm-quota
```

2. Configure the controller API endpoint for all users in `/etc/profile.d/slurm-quota.sh`:

```bash
export SLURM_QUOTA_URL=https://controller:9911/
```

When the API certificate is signed by a private CA or an in-house CA that is not in the OS trust store, install that CA
on every client node and point the CLI at it with `SLURM_QUOTA_CA_CERT`:

```bash
export SLURM_QUOTA_URL=https://controller:9911/
export SLURM_QUOTA_CA_CERT=/etc/slurm-quota/tls/ca.pem
```

3. Obtain an API token:

```bash
slurm-quota login --save
```

### Web dashboard<a name="web-dashboard"></a>

1. Install the web dashboard package on the node running Apache:

```bash
sudo dnf install slurm-quota-web
```

2. Install Apache/mod_wsgi packages:

```bash
sudo dnf install httpd mod_wsgi httpd-tools
```

3. Create the session signing key file in `/etc/slurm-quota/web-session.key`:

```bash
sudo sh -c 'openssl rand -hex 32 > /etc/slurm-quota/web-session.key'
sudo chmod 0400 /etc/slurm-quota/web-session.key
sudo chown apache:apache /etc/slurm-quota/web-session.key
```

4. Configure the web dashboard environment:

Edit `/etc/default/slurm-quota-web`. Uncomment and set at least:

```bash
SLURM_QUOTA_URL=https://controller:9911/
SLURM_QUOTA_WEB_SESSION_KEY_FILE=/etc/slurm-quota/web-session.key
SLURM_QUOTA_WEB_SECURE_COOKIES=1
```

Use the same `https://` API URL as on compute and login nodes.

> [!NOTE]
> When the API certificate is signed by a private CA or an in-house CA that is not in the OS trust store, set
> `SLURM_QUOTA_CA_CERT` on the web server host so the dashboard can verify the backend certificate. Omit it when the API
> certificate is already trusted by the system CA bundle.
>
> `SLURM_QUOTA_WEB_SECURE_COOKIES=1` marks the dashboard session cookie with the `Secure` attribute so browsers send it
> only over HTTPS. Use this when the site is served behind TLS at Apache (recommended for LDAP login in production).
>
> Additional optional variables are documented as comments in `/etc/default/slurm-quota-web`.

5. Configure Apache virtual host with mod_wsgi:

```apache
<VirtualHost *:80>
    ServerName quota.example.org

    WSGIDaemonProcess slurm-quota-web processes=2 threads=5 display-name=%{GROUP}
    WSGIProcessGroup slurm-quota-web
    WSGIScriptAlias / /usr/share/slurm-quota/web/wsgi/slurm-quota-web.wsgi
    # If you mount in a subdir (example: /quota), use:
    # WSGIScriptAlias /quota /usr/share/slurm-quota/web/wsgi/slurm-quota-web.wsgi

    Alias /static/ /usr/share/slurm-quota/web/static/
    # Keep the static prefix aligned with WSGIScriptAlias:
    # - WSGIScriptAlias /      -> Alias /static/
    # - WSGIScriptAlias /quota -> Alias /quota/static/
    <Directory /usr/share/slurm-quota/web/static>
        Require all granted
    </Directory>

    <Directory /usr/share/slurm-quota/web/wsgi>
        <Files slurm-quota-web.wsgi>
            Require all granted
        </Files>
    </Directory>

    ErrorLog /var/log/httpd/slurm-quota-web-error.log
    CustomLog /var/log/httpd/slurm-quota-web-access.log combined
</VirtualHost>
```

6. Enable and reload Apache:

```bash
sudo systemctl enable --now httpd
sudo apachectl configtest
sudo systemctl reload httpd
```

> [!NOTE]
> Security recommendations:
>
> - Keep the backend API bound to cluster local networks when possible.
> - Restrict dashboard access to trusted networks when possible.
> - Serve the REST API over HTTPS (`[tls]` in `serve.ini`) and terminate HTTPS/TLS at Apache for the web dashboard.
> - Enable `SLURM_QUOTA_WEB_SECURE_COOKIES=1` in `/etc/default/slurm-quota-web`.

## Usage<a name="usage"></a>

This section summarizes common use of the Slurm-quota executables. Man pages are available for each command after
install (for example `man slurm-quota`, `man slurm-quota-serve`).

> [!NOTE]
> RPM packages install `slurm-quota-serve`, `slurm-quota-sync` and `slurm-quota-web` in `/usr/libexec/slurm-quota/`,
> outside of the `PATH`, as they are normally run by systemd or the HTTP server. The examples below use this full path.
> With [manual installation](docs/installation-manual.md), all commands are in the `PATH`.

### `slurm-quota` Command<a name="slurm-quota-command"></a>

The CLI targets the REST API on the controller.

#### REST API URL<a name="rest-api-url"></a>

Set `SLURM_QUOTA_URL` to the API base URL. In production installations this is normally `https://controller:9911/` (see
[Installation](#compute-and-login-nodes)). On compute and login nodes, define it for all users (for example in
`/etc/profile.d/slurm-quota.sh`). For a one-off command:

```bash
SLURM_QUOTA_URL=https://controller:9911/ slurm-quota stats
```

When the API certificate is signed by a private CA, set `SLURM_QUOTA_CA_CERT` on the client host to the CA certificate
file:

```bash
export SLURM_QUOTA_URL=https://controller:9911/
export SLURM_QUOTA_CA_CERT=/etc/slurm-quota/tls/ca.pem
slurm-quota stats
```

The default URL when unset is `http://127.0.0.1:9911/` (plain HTTP on localhost, suitable for local testing on the
controller).

#### JWT token<a name="jwt-token"></a>

Most subcommands call the REST API with a Bearer JWT read from `$XDG_CONFIG_HOME/slurm-quota/token` (default
`~/.config/slurm-quota/token`). Set `SLURM_QUOTA_TOKEN` in the environment to override the saved token for a single
command.

With **LDAP** authentication, obtain and save a token once per user:

```bash
slurm-quota login --save
```

With **JWT** authentication, an administrator issues a token as root, then the user persists it:

```bash
export SLURM_QUOTA_TOKEN=$(sudo slurm-quota-token alice)
slurm-quota token --save
```

#### Subcommands<a name="subcommands"></a>

- `login`: Obtains a JWT token with LDAP authentication.

  ```bash
  slurm-quota login              # prompts for password, prints token to stdout
  slurm-quota login bob          # same for LDAP user bob
  slurm-quota login --save       # save token for automatic use by stats
  ```

- `token`: Shows metadata about the current API token (source, username, type, scopes, expiration). Use `--save` to
  persist the JWT from `SLURM_QUOTA_TOKEN` to the XDG config file (see JWT flow above). The `create`, `list` and
  `revoke` subcommands manage [application tokens](docs/application-tokens.md).

  ```bash
  slurm-quota token              # show current token information
  slurm-quota token --save       # save SLURM_QUOTA_TOKEN for automatic use by stats
  slurm-quota token create monitoring --scope stats:read:own --duration 180
  slurm-quota token list         # list own application tokens (--all for all users, admin only)
  slurm-quota token revoke <id>  # revoke an application token
  ```

- `stats`: Displays consumed CPU times, preallocated CPU times (with the number of jobs considered), and quotas for
  users and accounts. The consumption of a user is broken down by account below the user, and the consumption of an
  account by user below the account, unless `--no-breakdown` is given. With `--all`, add `--breakdown` to display this
  breakdown.

Examples:

```bash
slurm-quota stats                 # displays the current user and their accounts
slurm-quota stats alice           # details for user alice and their accounts
slurm-quota stats --user alice    # same as positional username
slurm-quota stats --account hpc   # only stats for account hpc
slurm-quota stats --all           # lists all users and all accounts
slurm-quota stats --all --breakdown  # same, with consumption of users on each account
slurm-quota stats --all --comments  # same, with comments of users and accounts
slurm-quota stats --no-breakdown  # current user without consumption on each account
slurm-quota stats --hours         # same stats displayed in hours
slurm-quota stats --seconds       # same stats displayed in seconds
```

> [!NOTE]
> `--account` is mutually exclusive with user selection (`--user` or positional username).

> [!NOTE]
> Color display of the status bar is disabled when standard output is not a terminal, or by setting the `NO_COLOR`
> environment variable. Consumed and preallocated times are displayed in whole minutes (rounded down) by default, in
> hours with `--hours` or in seconds with `--seconds`. These options change only the displayed unit: the REST API
> reports consumed and preallocated times in seconds, and quotas in minutes. Status bars are computed in seconds, like
> the quota check at job submission.

- `role`: Show or manage REST API roles (requires a saved token or `SLURM_QUOTA_TOKEN`).

Examples:

```bash
slurm-quota role show                  # show current user and role (GET /me)
slurm-quota role list                  # list all users with roles (admin only)
slurm-quota role grant operator bob    # grant operator role (admin only)
slurm-quota role grant manager bob     # grant manager role (admin only)
slurm-quota role revoke operator bob   # revoke operator role (admin only)
slurm-quota role revoke manager bob    # revoke manager role (admin only)
slurm-quota role managers list bob        # list accounts assigned to a manager
slurm-quota role managers add bob hpc     # assign account to a manager
slurm-quota role managers remove bob hpc  # remove account from a manager
```

- `user-quota` (requires operator or admin role): Sets a CPU quota for a user.

Examples:

```bash
slurm-quota user-quota alice 50000            # 50k CPU minutes
slurm-quota user-quota bob -1                 # unlimited
```

- `user-gpu-quota` (requires operator or admin role): Sets a GPU quota for a user.

Examples:

```bash
slurm-quota user-gpu-quota alice 10000        # 10k GPU minutes
slurm-quota user-gpu-quota bob -1             # unlimited GPU
```

- `account-quota` (requires operator or admin role): Sets a CPU quota for a Slurm account.

Examples:

```bash
slurm-quota account-quota projX 200000        # 200k CPU minutes for account projX
slurm-quota account-quota projY -1            # unlimited
```

- `account-gpu-quota` (requires operator or admin API role): Sets a GPU quota for a Slurm account.

Examples:

```bash
slurm-quota account-gpu-quota projX 50000   # 50k GPU minutes
slurm-quota account-gpu-quota projY -1      # unlimited GPU
```

- `comments` (requires operator or admin role): Sets or removes the free text comment of a user (`--user`) or an account
  (`--account`). Comments are displayed below user and account rows by `stats --comments` and in the web dashboard. The
  `--reason` of quota and `adjust` commands is appended to the comment of the user or account, unless
  `--no-save-comment` is given. The reason of `adjust consumption` is appended to the user comment, or to the account
  comment with `--comment-account`.

Examples:

```bash
slurm-quota comments --user alice "PhD student, thesis until 2027"
slurm-quota comments --account projX --clear                         # remove comment
slurm-quota account-quota projX 300000 --reason "extension granted"  # appended to projX comment
```

- `adjust consumption`: Adjusts consumed CPU/GPU time of one user on one account (operator or admin role required).

Examples:

```bash
slurm-quota adjust consumption --user alice --account projX --cpu --minutes=+30   # add 30 consumed CPU minutes
slurm-quota adjust consumption --user alice --account projX --gpu --minutes=-120  # subtract 120 consumed GPU minutes
slurm-quota adjust consumption --user alice --account projX --cpu --hours=+2      # add 2 consumed CPU hours
slurm-quota adjust consumption --user alice --account projX --cpu --seconds=-45   # subtract 45 consumed CPU seconds
```

> [!NOTE]
> - The delta must be explicitly signed (`+` or `-`), for example `+30` or `-30`.
> - Subtractions are clamped to zero: consumed time never becomes negative.

- `adjust quota`: Increases or decreases the CPU/GPU quota of one user or one account by a delta, instead of setting an
  absolute value (operator or admin role required).

Examples:

```bash
slurm-quota adjust quota --user alice --cpu --hours=+10                                # add 10 hours to CPU quota
slurm-quota adjust quota --account projX --gpu --minutes=-600 --reason "end of grant"  # remove 600 GPU minutes
```

> [!NOTE]
> - The delta must be explicitly signed (`+` or `-`). With `--seconds`, it must be a multiple of 60.
> - Unlimited quotas cannot be adjusted, and adjustments that would make the quota negative are refused.

- `default-quotas` (operator or admin role required): Displays the default CPU/GPU quotas applied to newly auto-created
  users/accounts.

Example:

```bash
slurm-quota default-quotas
```

- `set-default-quotas` (operator or admin role required): Sets one or more default quotas applied when a user/account is
  auto-created by the submission plugin. Existing users/accounts are not modified.

Examples:

```bash
slurm-quota set-default-quotas --user-cpu 50000 --account-cpu 200000
slurm-quota set-default-quotas --user-gpu 10000 --account-gpu 50000
slurm-quota set-default-quotas --user-cpu -1 --user-gpu -1 --account-cpu -1 --account-gpu -1
```

- `gpu-factors`: Displays the currently configured GPU load factors (operator or admin role).

Example:

```bash
slurm-quota gpu-factors
```

- `set-gpu-factor`: Configures the load factor for a GPU type through the REST API (operator or admin role required).
  Billed GPU minutes are calculated as `number_GPU × time_minutes × factor`. The default factor is 1.0 if no factor is
  configured for a GPU type. Argument _factor_ must be a positive float (> 0).

Examples:

```bash
slurm-quota set-gpu-factor h100 0.5    # Factor 0.5 for h100 GPUs
slurm-quota set-gpu-factor h200 0.8    # Factor 0.8 for h200 GPUs
slurm-quota set-gpu-factor default 1.0  # Default factor (used if type is not specified)
```

### `slurm-quota-serve` Command<a name="slurm-quota-serve-command"></a>

Launches an HTTP REST API JSON server with `GET /health`, `GET /stats` (JWT required), and `POST /login` when
`authentication.method=ldap`. Designed to work with systemd socket activation.

Examples:

```bash
# Manual launch (testing; must run as slurm user)
sudo -u slurm /usr/libexec/slurm-quota/slurm-quota-serve --host 127.0.0.1 --port 9911 --idle-timeout 600
sudo -u slurm /usr/libexec/slurm-quota/slurm-quota-serve --host 127.0.0.1 --port 9911 --idle-timeout 0  # no idle timeout

# Via systemd (recommended)
sudo systemctl start slurm-quota.socket
curl http://127.0.0.1:9911/health
```

The service automatically stops after a period of inactivity (600 seconds, ie. 10 minutes by default). This can be
disabled with `--idle-timeout 0` argument. The `stats` command queries this HTTP service (URL configurable via the
`SLURM_QUOTA_URL` environment variable).

Dump resolved configuration (passwords masked) and exit:

```bash
/usr/libexec/slurm-quota/slurm-quota-serve --dump-config
```

LDAP login when `authentication.method=ldap` with `curl`:

```bash
curl -s -X POST http://127.0.0.1:9911/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"secret"}'
```

Query `/stats` with a token:

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:9911/stats
```

> [!NOTE]
> For JWT-only authentication examples, see [docs/authentication-jwt.md](docs/authentication-jwt.md).

### `slurm-quota-token` Command<a name="slurm-quota-token-command"></a>

Issues JWT tokens for `authentication.method=jwt` (root only).

> [!NOTE]
> See [docs/authentication-jwt.md](docs/authentication-jwt.md) for configuration and usage examples.

### `slurm-quota-web` Command<a name="slurm-quota-web-command"></a>

Launches the web dashboard with built-in HTTP server.

This command is intended for local testing only; in production, run the web interface as a WSGI application behind a
production HTTP server (for example Apache with mod_wsgi). See [Web dashboard](#web-dashboard) under Installation.

Environment variables:

- `SLURM_QUOTA_URL`: base URL of the HTTP API (default `http://127.0.0.1:9911/`)
- `SLURM_QUOTA_CA_CERT`: path to a CA certificate file used to verify the API TLS certificate when `SLURM_QUOTA_URL`
  uses `https://` and the certificate is not trusted by the system store
- `SLURM_QUOTA_TOKEN`: service JWT for API calls; when set, the dashboard skips the browser login page; when not set,
  unauthenticated requests are redirected to the login form for LDAP authentication.
- `SLURM_QUOTA_WEB_SESSION_KEY_FILE`: path to a file containing the session signing key (required for LDAP
  authentication).
- `SLURM_QUOTA_WEB_SESSION_KEY`: session signing key passed directly (alternative to `SLURM_QUOTA_WEB_SESSION_KEY_FILE`)
- `SLURM_QUOTA_WEB_SECURE_COOKIES`: set to `1` to mark session cookies `Secure` (recommended behind HTTPS when using
  LDAP browser login)
- `SLURM_QUOTA_WEB_SESSION_DAYS`: browser session lifetime in days (default `7`)
- `SLURM_QUOTA_WEB_ASSETS_DIR`: custom templates/static directory
- `SLURM_QUOTA_WEB_HOST`, `SLURM_QUOTA_WEB_PORT`, `SLURM_QUOTA_WEB_DEBUG`: standalone server options
- `SLURM_QUOTA_WEB_ENV_FILE`: path to defaults file read by the WSGI script (default `/etc/default/slurm-quota-web`; not
  used by standalone CLI)

Examples:

```bash
SLURM_QUOTA_URL=http://127.0.0.1:9911/ /usr/libexec/slurm-quota/slurm-quota-web
SLURM_QUOTA_WEB_HOST=0.0.0.0 SLURM_QUOTA_WEB_PORT=8080 SLURM_QUOTA_URL=http://controller:9911/ \
  /usr/libexec/slurm-quota/slurm-quota-web
```

> [!NOTE]
> For service-token mode (`SLURM_QUOTA_TOKEN`), see [docs/authentication-jwt.md](docs/authentication-jwt.md).

### `slurm-quota-prune` Command<a name="slurm-quota-prune-command"></a>

Cleans orphaned or unused data from the database (root only). Dedicated selectors:

- `--preallocs`: remove orphaned preallocations (jobs not present in Slurm queue)
- `--users`: remove users with both consumed CPU and consumed GPU at 0
- `--accounts`: remove accounts with both consumed CPU and consumed GPU at 0
- `--all`: prune all categories above (default behavior when no selector is provided)
- `--user <username>`: limit preallocation and user pruning candidates to one username
- `--account <account>`: limit preallocation and account pruning candidates to one account (when combined with `--user`,
  only preallocations matching both are pruned)
- `--dry-run`: report how many preallocations/users/accounts would be removed, without deleting rows

Examples:

```bash
sudo slurm-quota-prune                  # default: same as --all
sudo slurm-quota-prune --preallocs      # prune only orphaned preallocations
sudo slurm-quota-prune --preallocs --user alice  # prune only orphaned preallocations of this user
sudo slurm-quota-prune --preallocs --account hpc # prune only orphaned preallocations of this account
sudo slurm-quota-prune --users          # prune only users with 0 consumed CPU/GPU
sudo slurm-quota-prune --users --user alice      # prune only this eligible user
sudo slurm-quota-prune --accounts       # prune only accounts with 0 consumed CPU/GPU
sudo slurm-quota-prune --accounts --account hpc  # prune only this eligible account
sudo slurm-quota-prune --dry-run        # preview removals without applying them
```

> [!NOTE]
> It is normally not necessary to execute this command under normal conditions. It may be useful in case of malfunction
> of the call to the `slurm-quota-charge` command by Slurm. Its execution is nevertheless safe, it can be executed if in
> doubt about the preallocated durations assigned to users.

### `slurm-quota-sync` Command<a name="slurm-quota-sync-command"></a>

Caches the user/account associations defined in Slurm in the database (`slurm` user only). They are used by
`job_submit.lua` to refuse jobs with invalid accounts, and by `slurm-quota-serve` to select the accounts and users in
statistics without querying Slurm accounting. The `slurm-quota-sync.timer` systemd timer runs it every 5 minutes. When
`sacctmgr` fails or reports no user association, the cache is left unchanged.

After adding associations with `sacctmgr`, synchronize them immediately so that jobs of new users are not refused until
the next periodic synchronization:

```bash
sudo systemctl start slurm-quota-sync.service
```

It can also be run manually as `slurm` user, for example to debug a failing synchronization:

```bash
sudo -u slurm /usr/libexec/slurm-quota/slurm-quota-sync --debug
```

### `slurm-quota-reallocate` Command<a name="slurm-quota-reallocate-command"></a>

Attributes legacy consumption held by the temporary `(unattributed)` user and account, after an upgrade from version 3,
to actual user/account pairs based on Slurm accounting (root only). User and account consumptions are preserved, unless
users are corrected with `--correct-users`. See
[upgrade from version 3 to 4](docs/upgrade-v3-to-v4.md#5-reallocate-unattributed-consumption) for details.

```bash
sudo slurm-quota-reallocate --starttime 2025-01-01 --dry-run  # preview the reallocation
sudo slurm-quota-reallocate --starttime 2025-01-01            # apply it
sudo slurm-quota-reallocate --starttime 2025-01-01 --correct-users --dry-run  # preview corrections of users
```

## Upgrade<a name="upgrade"></a>

The following guides cover upgrades beyond routine RPM package updates:

- [Migrate from manual installation to RPM packages](docs/migration-manual-to-rpm.md)
- [Database migrations](docs/database-migrations.md)
- [Upgrade from version 2 to 3](docs/upgrade-v2-to-v3.md)
- [Upgrade from version 3 to 4](docs/upgrade-v3-to-v4.md)

## Development<a name="development"></a>

### Tests<a name="tests"></a>

The repository includes unit tests under `tests/unit/` (one module per source module under `src/slurm_quota/`, with one
`TestCase` class per function) and functional CLI tests under `tests/functional/` (one module per command). They are
standard `unittest.TestCase` classes; the recommended runner is **pytest** (as in CI), with optional coverage reports
configured in `pyproject.toml`.

> [!NOTE]
> From the repository root, use a virtual environment on distributions that restrict system-wide `pip` (e.g. PEP 668):

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
python -m pip install -U pip
python -m pip install ".[dev]"
```

Run the full suite (quiet mode, coverage for the loaded `slurm-quota` module, terminal + `coverage.xml`):

```bash
python -m pytest
```

## Acknowledgements<a name="acknowledgements"></a>

The development of this project was funded by [**ISDM-Meso**](https://isdm.umontpellier.fr/), part of the
[University of Montpellier](https://www.umontpellier.fr/en/).

<p align="center">
  <a href="https://isdm.umontpellier.fr/">
    <img src="https://isdm.umontpellier.fr/wp-content/uploads/2025/02/Logo-ISDM-couleur.png" alt="ISDM (Institut des Sciences des Données de Montpellier) logo" height="60" />
  </a>
  <a href="https://www.umontpellier.fr/en/">
    <img src="https://www.umontpellier.fr/wp-content/uploads/2025/12/logo_um_2022_rouge_h73.png" alt="University of Montpellier logo" height="60" />
  </a>
</p>

ISDM stands for *Institut des Sciences des Données de Montpellier*. ISDM-Meso is the ISDM mesocentre (mesocenter), i.e.
a shared mid-scale research computing facility providing HPC and data services to research teams, bridging local
institutional resources and national/international supercomputing centers. This tool was developed in that operational
context to support the administration of Slurm-based clusters.

## License<a name="license"></a>

This project is licensed under the GNU General Public License v2.0 or later (GPL-2.0-or-later). See [LICENSE](LICENSE)
for the full text.
