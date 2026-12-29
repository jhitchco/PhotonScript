/* PS-325: System page, "Mount power" panel. */
(function () {
    var body = document.getElementById('mpBody');
    var cycle = document.getElementById('mpCycle');
    var on = document.getElementById('mpOn');
    var check = document.getElementById('mpCheck');
    if (!body) return;
    var note = '', timer = null;

    function when(iso) {
        var d = new Date(iso);
        return isNaN(d) ? '' : d.toLocaleString();
    }
    function render(d) {
        var lines = [], level = 'ok', sum;
        var usb = d.mount_on_usb === true ? 'yes' : d.mount_on_usb === false ? 'no' : 'unknown';
        if (d.running) {
            sum = 'working: ' + d.running.step;
            level = 'info';
            lines.push('Working: ' + d.running.step + '.');
        } else if (d.outlet_left_off) {
            sum = 'the mount may be OFF';
            level = 'fail';
            lines.push('The mount may still be off. Use "Turn it on".');
        } else if (!d.configured) {
            sum = 'login not set up';
            level = '';
            lines.push('The power switch login is not set up on the scope PC.');
        } else {
            sum = 'ready; mount on USB: ' + usb;
            if (d.mount_on_usb === false) level = 'warn';
        }
        lines.push('Mount on USB: ' + usb + '.');
        if (!d.running && d.blocked) lines.push('Power cycle not allowed now: ' + d.blocked + '.');
        if (d.last) lines.push('Last time (' + when(d.last.finished || d.last.started) + '): ' + d.last.detail);
        if (note) lines.push(note);
        body.textContent = lines.join('\n');
        cycle.disabled = !!(d.running || d.blocked || !d.configured);
        on.disabled = !!(d.running || !d.configured);
        check.disabled = !!(d.running || !d.configured);
        Fold.status('mpFold', level, sum);
        clearTimeout(timer);
        if (d.running) timer = setTimeout(load, 3000);
    }
    function load() {
        fetch('/api/mount/power').then(function (r) { return r.json(); }).then(render)
            .catch(function (e) {
                body.textContent = 'error: ' + e;
                Fold.status('mpFold', 'fail', 'unavailable');
                clearTimeout(timer);
                timer = setTimeout(load, 5000);
            });
    }
    function post(action) {
        note = '';
        cycle.disabled = on.disabled = check.disabled = true;
        fetch('/api/mount/power', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                   body: JSON.stringify({action: action, confirm: true})})
            .then(function (r) { return r.json(); })
            .then(function (d) { note = d.detail || ''; load(); })
            .catch(function (e) { note = 'error: ' + e; load(); });
    }
    cycle.onclick = function () {
        if (confirm('Cut the mount\'s power for a minute, then turn it back on?\n\n' +
                    'Make sure nobody is working on the telescope.')) post('cycle');
    };
    on.onclick = function () {
        if (confirm('Turn the mount\'s outlet on?\n\n' +
                    'Make sure nobody is working on the telescope.')) post('on');
    };
    check.onclick = function () {
        check.disabled = true;
        note = 'Testing the login...';
        fetch('/api/mount/power/check').then(function (r) { return r.json(); })
            .then(function (d) {
                note = d.ok ? 'Login works. Outlet ' + d.outlet + ' is "' + d.name + '".' : 'Login test failed: ' + d.detail;
                load();
            })
            .catch(function (e) { note = 'error: ' + e; load(); });
    };
    load();
})();
