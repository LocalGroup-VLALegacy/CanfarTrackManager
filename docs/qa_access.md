# Read-only access to QA pages for reviewers

Reviewers open QA pages in a browser through CANFAR's ARC files service:

    https://ws-uv.canfar.net/arc/files/projects/<space>/<products path>/<EB>/iter_<n>/index.html

**Log in at https://www.canfar.net first, in the same browser.** The files service only knows who
you are from that login. Without it the request is anonymous and the page answers

    PermissionDenied: vos://cadc.nrc.ca~arc/projects/<space>

even for the space's owner. Log in, then reload the QA link. The login lasts a few days, so the error
returns when it expires; the fix is the same.

They need a CADC account, and read access to the QA folder and nothing else in the project space.
That access comes from a CADC group that holds read-only rights to the folder through a POSIX ACL.
An ACL set from a session is exactly what Storage Management's "Read" setting writes: the ARC
service reports it as the node's `groupread` property (tested 2026-11-21).

The project group (e.g. `VVINGS`) is for operators who need read/write on the whole space. The QA
group is separate, so reviewers never see `tracks/`, `inbox/` or `secrets/`.

Setting it up: `getting_started.md`, step 7. The controller sets group read (`setfacl`, with a
default entry) on every new track and iteration folder when `qa.group` is set, because files
moved in from the track database keep their old ACLs. The group must resolve in the controller's
session (`getent group <qa.group>`), so the controller's account must be a member and its session
must start after joining.

## Check it with a reviewer account (needs a second CADC account in the group)

1. While logged in at https://www.canfar.net, the reviewer opens
   `https://ws-uv.canfar.net/arc/files/projects/<space>/<name>/calibrated/products/index.html`. Expected:
   the page opens with no further login.
2. They open a track's QA page and an interactive plot from it.
3. They try `.../arc/files/projects/VVINGS/vla-calib/<run>/state/summary.json` (or any file outside
   the QA folder). Expected: 403.
4. An account outside the group gets 403 on the QA page too.

If step 1 shows `PermissionDenied`, check first that the reviewer is logged in at canfar.net in
that browser (see the top of this page). If it still asks for a login or fails, the browser isn't
passing the CANFAR login to the files service. Report that, and fall back to the external webserver (plan §5, Path A).

## Adding or removing a reviewer later

Change the group's members in Group Management. Nothing on `/arc` changes. A reviewer added while
logged in may need to log out and back in at canfar.net. Their access ends as soon as they are
removed from the group.
