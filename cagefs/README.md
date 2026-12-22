# Optional CageFS ownership guard

Use on a Plesk Linux host with two local accounts sharing a subscription home. The deployment account owns website code. PHP-FPM runs as the CageFS-enabled runtime account. Some maintenance operations can leave private CageFS directories assigned to the deployment account, blocking PHP-FPM workers. This component checks for that condition independently of the two-user setup script.

## Scope

* An administrator explicitly lists each domain, runtime user and deployment user. Verify the mapping against the active PHP pool and Plesk before enrollment. Keep account mappings outside the checkout and exclude them from issues, logs posted online and pull requests.
* The guard checks the exact home under /var/www/vhosts, both account records, distinct UIDs, and the owner of .cagefs. Extra accounts sharing a home require manual review. The home can belong to either account. By default, the .cagefs directory must already belong to the runtime account.
* The guard checks 14 known directory paths under .cagefs/var. It requires var, var/spool and var/spool/cron. Other known paths are checked when present. No recursive tree walk, file changes, symlink traversal, submounts or directory creation. Stop and review unknown owners. The deployment account must have CageFS disabled and the runtime account must have it enabled before any repair.
* The guard changes only the owner UID on the pinned directories previously owned by the deployment user. Group and mode are checked afterward. It never runs chmod, setfacl, remounts or restarts. A concurrent change or I/O error can interrupt a repair. Review the log and check again before retrying.
* A timer runs about two minutes after each completion. Clean automatic runs skip the vendor CLI. The optional PHP-FPM drop-in starts the same one-shot service before a pool service starts. Wants and After allow PHP-FPM to proceed if the check fails. A check can delay startup up to the service timeout of 30 seconds. There is no restart of an active PHP-FPM service during installation. Changes between runs can briefly affect a site. The guard leaves the upstream cause unchanged.

## Install

Requires root, Linux with procfs, systemd, Bash, Python 3.9 or newer at /usr/bin/python3 and /usr/sbin/cagefsctl. Use a reviewed root-controlled checkout. Keep the guard outside tenant homes. Run the following in the cagefs directory. Create /etc/rp-cagefs-guard.conf as a root-owned file with mode 0600. Use one line per site with the domain, runtime user and deployment user separated by spaces. Replace the fictional values below with the locally verified mapping.

    example.com site_runtime site_owner

### Optional repair of the .cagefs directory itself

If the deployment user owns both the subscription home and the .cagefs directory, first verify the two accounts against Plesk. To include the .cagefs directory itself in the check and repair for that site, append the literal fourth field shown here.

    example.com site_runtime site_owner include-cagefs

This option permits a transfer only from the named deployment user to the runtime user. The directory must be on the same mount as the home, have mode 0771 and belong to group psacln. The guard checks the directory tree and account states before writing. It repairs the known child paths first and changes the owner of .cagefs last. The dot in a drift report denotes .cagefs itself. Website content and the home directory remain outside the repair scope.

Install the updated guard before adding the fourth field. Older versions reject the entire configuration if any line has four fields. Keep the previous configuration and restore it before reverting the program.

### Check and enable

Check first. Exit codes are 0 for clean or successfully repaired, 1 for drift in check mode, and 2 for errors. A check performs no ownership changes.

    bash install.sh check

Review all drift. To correct verified mappings, run the next commands. The apply option covers every entry, so start with a single domain.

    /usr/bin/python3 -I guard.py --apply
    bash install.sh check

Enable only after a clean check. Omit the unit argument to install the timer alone. The optional argument names a Plesk systemd service. The startup check covers all enrolled domains, including those served by other pools.

    bash install.sh enable plesk-php83-fpm.service
    systemctl list-timers rp-cagefs-guard.timer
    journalctl -u rp-cagefs-guard.service -n 30 --no-pager
    /usr/bin/python3 -I /usr/local/sbin/rp-cagefs-guard --check

Monitor guard failures and REPAIRED messages. Check the site response and PHP-FPM logs after repairs. A successful one-shot normally shows inactive between runs. Test the startup ordering during a planned maintenance window. Do not force a production outage to test the timer. For changes to the mappings, prepare a separate root-controlled file, check it with guard.py --check --config PATH and replace the configuration atomically after review.

## Remove

    bash install.sh remove

This disables the timer and removes only the guard files and its named drop-ins. It retains the configuration and existing ownership. Remove the configuration separately if retiring the component. No PHP-FPM restart is necessary. Review the journal before any manual ownership rollback. Returning directories to a deployment account can reproduce an outage.

## Test

    python3 -B -m unittest -v
    systemd-analyze verify rp-cagefs-guard.service rp-cagefs-guard.timer

Unit tests use temporary directories, simulated account identities, simulated CageFS status and simulated ownership changes. Verify against a real host before expanding coverage.
