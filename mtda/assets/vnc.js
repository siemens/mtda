// --------------------------------------------------------------------------
// Load VNC video stream
// --------------------------------------------------------------------------
//
// This software is a part of MTDA.
// Copyright (C) 2026 Siemens AG
//
// --------------------------------------------------------------------------
// SPDX-License-Identifier: MIT
// --------------------------------------------------------------------------

import * as WebUtil from '../novnc/app/webutil.js';
import RFB from '../novnc/core/rfb.js';

var rfb;
var desktopName;
var retryTimer = null;
var viewOnlyMode = false;
// the video is denied while the target is locked by another key
var suspended = false;
// a video stream was announced (resumed once no longer suspended)
var requested = false;

function vnc_close() {
    clearTimeout(retryTimer);
    retryTimer = null;
    if (rfb) {
        rfb.removeEventListener("disconnect", disconnected);
        try {
            rfb.disconnect();
        } catch (e) {
            // already disconnected
        }
        rfb = null;
    }
}

export function vnc_suspend(on) {
    on = !!on;
    if (on === suspended) {
        return;
    }
    suspended = on;
    if (suspended) {
        vnc_close();
        status("Video: target locked", "#FF5F57");
    } else if (requested) {
        vnc_load();
    }
}

export function vnc_view_only(viewOnly) {
    viewOnlyMode = !!viewOnly;
    if (rfb) {
        rfb.viewOnly = viewOnlyMode || WebUtil.getConfigVar('view_only', false);
    }
}

function updateDesktopName(e) {
    desktopName = e.detail.name;
}

function status(text, color) {
    document.getElementById('vnc_status').innerHTML = '<span style="color: ' + color + ';"><b>' + text + '</b></span>';
}

function connected(e) {
    status("Video", "green");
}

function disconnected(e) {
    if (suspended) {
        return;
    }
    status("Video: retrying", "orange");
    clearTimeout(retryTimer);
    retryTimer = setTimeout(vnc_load, 3000);
}

WebUtil.initLogging(WebUtil.getConfigVar('logging', 'warn'));
// the video is served by mtda-www (relayed over the connection to the
// agent): connect to the page's own host and port, relative to its path
// (it may be served through a reverse proxy under a path prefix)
var host = WebUtil.getConfigVar('host', window.location.host);
var password = ''
var path = WebUtil.getConfigVar(
    'path', (window.MTDA_BASE || '/').replace(/^\//, '') + 'video');

// If a token variable is passed in, set the parameter in a cookie.
// This is used by nova-novncproxy.
var token = WebUtil.getConfigVar('token', null);
if (token) {
    // if token is already present in the path we should use it
    path = WebUtil.injectParamIfMissing(path, "token", token);

    WebUtil.createCookie('token', token, 1)
}

export function vnc_load() {

    requested = true;
    if (suspended) {
        return;
    }

    // called again on reconnects: replace the previous connection
    vnc_close();

    status("Connecting", "orange");

    if (!host) {
        status('Must specify host in URL', 'error');
    }

    var url;

    if (WebUtil.getConfigVar('encrypt',
                             (window.location.protocol === "https:"))) {
        url = 'wss';
    } else {
        url = 'ws';
    }

    url += '://' + host + '/' + path;
    // input of the video is sent on behalf of the session of the page
    var session = localStorage.getItem('session');
    if (session) {
        url += (url.includes('?') ? '&' : '?') +
               'session=' + encodeURIComponent(session);
    }

    rfb = new RFB(document.getElementById('video'), url,
                  { repeaterID: WebUtil.getConfigVar('repeaterID', ''),
                    shared: WebUtil.getConfigVar('shared', true),
                    credentials: { password: password } });
    rfb.viewOnly = viewOnlyMode || WebUtil.getConfigVar('view_only', false);
    rfb.addEventListener("connect",  connected);
    rfb.addEventListener("disconnect", disconnected);
    rfb.addEventListener("desktopname", updateDesktopName);
    rfb.scaleViewport = WebUtil.getConfigVar('scale', true);
    rfb.resizeSession = WebUtil.getConfigVar('resize', false);
}
