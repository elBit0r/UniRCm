"""Private Chromium tabs with origin-bound, opt-in Web form autofill."""
import json

from PyQt6.sip import isdeleted
from PyQt6.QtCore import QFile, QObject, QTimer, Qt, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                             QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget)

from remote_manager.session import SessionStatus
from remote_manager.ui.credentials import ConnectionAuthenticationDialog, CredentialsEditor, decorate_buttons
from remote_manager.ui.icons import action_icon
from remote_manager.web_options import allows_web_autofill, origin, validate_web_options, web_url


# Shared by manual field selection, automatic detection, and autofill.
_FORM_FIELDS = r"""
    const inputs = () => [...document.querySelectorAll('input')];
    const isUsername = field => ['text', 'email', 'tel', 'number'].includes(field.type);
    const visible = field => !field.disabled && !field.readOnly &&
        field.getClientRects().length && getComputedStyle(field).visibility === 'visible';
    const matches = (field, [key, value, type]) =>
        field.getAttribute(key) === value && field.type === type;
    const find = descriptor => {
        const fields = inputs().filter(field => matches(field, descriptor));
        return fields.length === 1 && visible(fields[0]) ? fields[0] : null;
    };
    const describe = field => {
        for (const key of ['id', 'name']) {
            const value = field.getAttribute(key);
            if (value && value.length <= 256 && find([key, value, field.type]) === field)
                return [key, value, field.type];
        }
        return null;
    };
    const action = form => {
        if (!form) return null;
        if (form.method !== 'post' || new URL(form.action).origin !== location.origin)
            return false;
        for (const submit of form.elements) {
            if (submit.type !== 'submit' && submit.type !== 'image') continue;
            if ((submit.hasAttribute('formaction') &&
                 new URL(submit.formAction).origin !== location.origin) ||
                (submit.hasAttribute('formmethod') && submit.formMethod !== 'post'))
                return false;
        }
        return form.action;
    };
"""

# Run only in the main frame's isolated world. Discovery returns identifiers,
# and autofill rechecks the address and form before touching either input.
_FORM_SCRIPT = r"""
(({url, login, credentials}) => {
    if (location.href !== new URL(url).href) return null;
""" + _FORM_FIELDS + r"""
    if (!login) {
        const fields = inputs();
        const users = fields.filter(isUsername);
        const pairs = [];
        for (const password of fields.filter(field => field.type === 'password')) {
            const passwordId = describe(password);
            const endpoint = action(password.form);
            if (!passwordId || endpoint === false) continue;
            for (const user of users.filter(field => field.form === password.form)) {
                const username = describe(user);
                if (username) pairs.push({username, password: passwordId, action: endpoint, url: location.href});
                if (pairs.length >= 100) return pairs;
            }
        }
        return pairs;
    }
    const username = find(login.username);
    const password = find(login.password);
    if (!username || !password || username.form !== password.form ||
        action(password.form) !== login.action) return false;
    if (!credentials) return true;
    if ((username.value && username.value !== username.defaultValue &&
         username.value !== credentials.username) ||
        (password.value && password.value !== credentials.password)) return false;
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    set.call(username, credentials.username);
    if (username.value !== credentials.username) return false;
    set.call(password, credentials.password);
    for (const field of [username, password]) {
        field.dispatchEvent(new Event('input', {bubbles: true}));
        field.dispatchEvent(new Event('change', {bubbles: true}));
    }
    return true;
})(%s)
"""


# Observe the user's submit gesture without changing the site's submission.
# The page cannot access the isolated channel, and the renderer reports only once.
_CAPTURE_SCRIPT = r"""
(target => {
    if (location.origin !== new URL(target).origin || typeof qt === 'undefined') return;
""" + _FORM_FIELDS + r"""
    const edited = new WeakSet();
    let reported = false;
    let receiver;
    new QWebChannel(qt.webChannelTransport, channel => {
        receiver = channel.objects.loginCapture;
    });
    document.addEventListener('input', event => {
        if (event.isTrusted && event.target instanceof HTMLInputElement)
            edited.add(event.target);
    }, true);

    function report(event, form) {
        if (!event.isTrusted || reported || !receiver) return;
        const fields = inputs().filter(field => field.form === form && visible(field));
        const passwords = fields.filter(field => field.type === 'password');
        if (passwords.length !== 1) return;
        const [password] = passwords;
        if (!edited.has(password) || !password.value ||
                password.autocomplete.split(/\s+/).includes('new-password')) return;
        const users = fields.filter(field => isUsername(field) && field.value.trim());
        const marked = users.filter(field => field.autocomplete.split(/\s+/).includes('username'));
        const typed = users.filter(field => edited.has(field));
        const candidates = marked.length ? marked : typed.length ? typed : users;
        if (candidates.length !== 1) return;
        const [user] = candidates;
        const username = describe(user);
        const passwordId = describe(password);
        const endpoint = action(form);
        if (!username || !passwordId || endpoint === false) return;
        reported = true;
        receiver.offer(JSON.stringify({username, password: passwordId, action: endpoint,
                                       url: location.href}), user.value, password.value);
    }

    document.addEventListener('submit', event => {
        if (event.target instanceof HTMLFormElement) report(event, event.target);
    }, true);

    // Some applications explicitly mark a submit button without using a form.
    document.addEventListener('click', event => {
        const button = event.target instanceof Element && event.target.closest(
            'button[type="submit"], input[type="submit"]');
        if (button && !button.form && !button.disabled) report(event, null);
    }, true);
})(%s);
"""


class LoginCapture(QObject):
    def __init__(self, session, parent):
        super().__init__(parent)
        self.session = session

    @pyqtSlot(str, str, str)
    def offer(self, metadata, username, password):
        self.session.offer_login_save(metadata, username, password)


class LoginSetup(QDialog):
    def __init__(self, pairs, credential, parent):
        super().__init__(parent)
        self.setWindowTitle(self.tr('Configure Web sign-in'))
        layout = QFormLayout(self)
        site = QLabel(pairs[0]['url'])
        site.setTextFormat(Qt.TextFormat.PlainText)
        site.setWordWrap(True)
        layout.addRow(self.tr('Login page'), site)
        self.fields = QComboBox()
        for pair in pairs:
            user, password = pair['username'], pair['password']
            self.fields.addItem(f'{user[0]}={user[1]}  /  {password[0]}={password[1]}', pair)
        if len(pairs) > 1:
            self.fields.insertItem(0, self.tr('Select the username and password fields'))
            self.fields.setCurrentIndex(0)
        layout.addRow(self.tr('Login fields'), self.fields)
        self.editor = None
        if credential is None:
            self.editor = CredentialsEditor({}, self)
            self.editor.form.setRowVisible(self.editor.key_passphrase, False)
            self.editor.form.setRowVisible(self.editor.show_key_passphrase, False)
            self.editor.form.insertRow(0, self.tr('Username'), self.editor.username)
            layout.addRow(self.editor)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText(self.tr('Save and fill'))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self.tr('Cancel'))
        decorate_buttons(buttons)
        layout.addRow(buttons)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        def update_save():
            values = self.editor.values() if self.editor is not None else credential
            save.setEnabled(bool(self.fields.currentData() and values['username'] and values['password']))

        self.fields.currentIndexChanged.connect(update_save)
        if self.editor is not None:
            self.editor.username.textChanged.connect(update_save)
            self.editor.password.textChanged.connect(update_save)
        update_save()


class WebPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, kind, is_main_frame):
        if not is_main_frame:
            return super().acceptNavigationRequest(url, kind, is_main_frame)
        return url.scheme() in ('http', 'https') and '@' not in url.authority()

    def javaScriptConsoleMessage(self, level, message, line, source):
        # A page can log values from its login form. Keep them out of application logs.
        pass


class WebSession(QWidget):
    exited = pyqtSignal(int)

    def __init__(self, profile, vault, parent=None):
        super().__init__(parent)
        self.profile_id = profile['id']
        self.vault = vault
        self.options = profile.get('terminal_options', {})
        self.web_options = profile['web_options']
        self.target = web_url(self.web_options['url'])
        self.session_status = SessionStatus('web', self.target.host(), profile['port'], parent=self)
        self._running = True
        self._loaded = False
        self._filled = False
        self._attempts = 0
        self._generation = 0
        self._certificate_failed = False
        self._capture_script = None

        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        layout.addLayout(toolbar)
        self.browser = QWebEngineView(self)
        self.private_profile = QWebEngineProfile(self)
        self.page = WebPage(self.private_profile, self.browser)
        self.browser.setPage(self.page)
        self._watch_first_login()
        for label, icon, tooltip, callback in (
            ('Back', 'Back', 'Go to the previous Web page.', self.browser.back),
            ('Forward', 'Forward', 'Go to the next Web page.', self.browser.forward),
            ('Reload', 'Refresh', 'Reload the current Web page.', self.browser.reload),
        ):
            button = QPushButton(action_icon(self, icon), self.tr(label))
            button.setToolTip(self.tr(tooltip))
            button.clicked.connect(callback)
            toolbar.addWidget(button)
        self.configure_button = QPushButton(action_icon(self, 'Edit'), self.tr('Configure sign-in'))
        self.configure_button.setToolTip(self.tr('Choose the login fields and save their vault credential.'))
        self.configure_button.clicked.connect(self.configure)
        toolbar.addWidget(self.configure_button)
        self.address = QLineEdit(readOnly=True)
        toolbar.addWidget(self.address, 1)
        self.http_warning = QLabel(self.tr('Unencrypted HTTP. The site receives your password without encryption when you sign in.'))
        self.http_warning.setWordWrap(True)
        layout.addWidget(self.http_warning)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        layout.addWidget(self.browser, 1)
        self.setFocusProxy(self.browser)
        self.timer = QTimer(self, interval=300)
        self.timer.timeout.connect(self._try_fill)
        self.browser.loadStarted.connect(self._loading)
        self.browser.loadFinished.connect(self._finished)
        self.browser.urlChanged.connect(self._url_changed)
        self.page.certificateError.connect(self._certificate_error)
        self.page.authenticationRequired.connect(self._authenticate)
        self._url_changed(self.target)
        self.browser.load(self.target)

    def apply_options(self, options):
        self.options = options

    def is_running(self):
        return self._running

    def stop(self):
        if not self._running:
            return
        self._running = False
        self.timer.stop()
        self._stop_watching_login()
        self.vault = None
        self.browser.stop()
        self.setFocusProxy(None)
        self.browser.hide()
        # A profile must outlive its pages, even if the disconnected tab stays open.
        self.page.destroyed.connect(self.private_profile.deleteLater)
        self.browser.deleteLater()
        self.setEnabled(False)
        self.session_status.finish(intentional=True)
        self.exited.emit(0)

    def _loading(self):
        self._generation += 1
        self._loaded = False
        self._certificate_failed = False
        self._start_fill()
        self.session_status.set_state('connecting')

    def _finished(self, ok):
        if not self._running:
            return
        self._loaded = ok
        self.session_status.set_state('connected' if ok else 'error')
        if not ok and not self._certificate_failed:
            self.notice.setText(self.tr('Unable to load the Web page.'))
        self._start_fill()

    def _url_changed(self, url):
        self._generation += 1
        self.address.setText(url.toDisplayString(QUrl.UrlFormattingOption.RemoveUserInfo))
        self.http_warning.setVisible(url.scheme() == 'http')
        if not self._certificate_failed:
            if origin(url) == origin(self.target) and allows_web_autofill(self.target, self.web_options):
                if self.web_options.get('login'):
                    self.notice.clear()
                elif self._capture_script is not None:
                    self.notice.setText(self.tr('Sign in normally. UniRCm will offer to save a recognized login form.'))
                else:
                    self.notice.setText(self.tr('Choose Configure sign-in to select the login fields manually.'))
            elif url.scheme() == 'http' and origin(url) == origin(self.target):
                self.notice.setText(self.tr('To use autofill on HTTP, enable it in the connection properties and reopen the tab.'))
            else:
                self.notice.clear()
        self._start_fill()

    def _certificate_error(self, error):
        self._certificate_failed = True
        error.rejectCertificate()
        self.notice.setText(self.tr('The Web server certificate could not be verified.'))
        self._start_fill()

    def _authenticate(self, url, authenticator):
        if url.scheme() != 'https' or origin(url) != origin(self.target):
            return
        # HTTP authentication is separate from stored HTML form autofill.
        dialog = ConnectionAuthenticationDialog(
            {'protocol': 'web', 'host': url.host(), 'port': origin(url)[2]},
            ('username', 'password'), self)
        result = dialog.exec()
        if isdeleted(dialog):
            return
        if result == QDialog.DialogCode.Accepted and self._running:
            values = dialog.values()
            authenticator.setUser(values['username'])
            authenticator.setPassword(values['password'])
        dialog.deleteLater()

    def _watch_first_login(self):
        if self.web_options.get('login') or not allows_web_autofill(self.target, self.web_options):
            return
        library = QFile(':/qtwebchannel/qwebchannel.js')
        if not library.open(QFile.OpenModeFlag.ReadOnly):
            return
        channel_source = bytes(library.readAll()).decode('utf-8')
        library.close()
        world = QWebEngineScript.ScriptWorldId.ApplicationWorld.value
        channel = QWebChannel(self.page)
        channel.registerObject('loginCapture', LoginCapture(self, channel))
        self.page.setWebChannel(channel, world)

        script = QWebEngineScript()
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
        script.setWorldId(world)
        script.setRunsOnSubFrames(False)
        target = bytes(self.target.toEncoded()).decode('ascii')
        script.setSourceCode(channel_source + '\n' + _CAPTURE_SCRIPT % json.dumps(target))
        self.page.scripts().insert(script)
        self._capture_script = script

    def _stop_watching_login(self):
        if self._capture_script is not None:
            self.page.scripts().remove(self._capture_script)
            self.page.setWebChannel(None)
            self._capture_script = None

    def offer_login_save(self, metadata, username, password):
        if (not self._running or self._certificate_failed or self._capture_script is None
                or self.web_options.get('login')):
            return
        try:
            login = json.loads(metadata)
            validate_web_options(dict(self.web_options, login=login))
            if not login or not username.strip() or not password:
                return
        except ValueError:
            return

        self._stop_watching_login()
        message = QMessageBox(self)
        message.setWindowTitle(self.tr('Save Web sign-in'))
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(self.tr('Save the sign-in for {host} in the encrypted vault?').format(
            host=web_url(login['url']).authority()))
        save = message.addButton(self.tr('Save to vault'), QMessageBox.ButtonRole.AcceptRole)
        save.setIcon(action_icon(self, 'OK'))
        save.setToolTip(self.tr('Save the fields and credential for future visits.'))
        skip = message.addButton(self.tr('Not now'), QMessageBox.ButtonRole.RejectRole)
        skip.setIcon(action_icon(self, 'Cancel'))
        skip.setToolTip(self.tr('Continue without saving this sign-in.'))
        message.setDefaultButton(skip)
        message.setEscapeButton(skip)
        message.exec()
        if isdeleted(message):
            return
        accepted = message.clickedButton() is save
        message.deleteLater()
        if accepted and self._running:
            values = {'username': username, 'password': password}
            self._save_login(login, None if values == self._saved_credential() else values, fill=False)

    def _on_target(self):
        return (self._running and self._loaded and not self._certificate_failed
                and allows_web_autofill(self.target, self.web_options)
                and origin(self.browser.url()) == origin(self.target))

    def _run_form_script(self, payload, callback):
        self.page.runJavaScript(_FORM_SCRIPT % json.dumps(payload),
                                QWebEngineScript.ScriptWorldId.ApplicationWorld.value, callback)

    def _saved_credential(self):
        profiles = self.vault.profiles(self.profile_id)
        if not profiles or profiles[0].get('web_options') != self.web_options:
            return None
        try:
            profile = self.vault.effective_profile(profiles[0])
        except ValueError:
            return None
        if profile['username'] and profile['password']:
            return {key: profile[key] for key in ('username', 'password')}
        return None

    def _start_fill(self):
        login = self.web_options.get('login')
        available = self._on_target()
        self.configure_button.setEnabled(available)
        if (not self._filled and available and login
                and self.browser.url() == QUrl(login['url'])):
            self._attempts = 40
            self.timer.start()
        else:
            self.timer.stop()

    def _try_fill(self):
        self.timer.stop()
        if not self._on_target() or self._filled:
            return
        login = self.web_options['login']
        if self.browser.url() != QUrl(login['url']):
            return
        self._attempts -= 1
        generation = self._generation
        payload = {'url': login['url'], 'login': login}

        def ready(found):
            if not self._on_target() or generation != self._generation:
                return
            if found:
                credential = self._saved_credential()
                if credential:
                    self._run_form_script(dict(payload, credentials=credential), filled)
                else:
                    self.notice.setText(self.tr('Configure sign-in to associate a vault credential.'))
            elif self._attempts:
                self.timer.start()
            else:
                self.notice.setText(self.tr('The saved login fields were not found. Configure sign-in again.'))

        def filled(ok):
            if self._running and generation == self._generation:
                self._filled = bool(ok)
                self.notice.setText(self.tr('Credentials filled. Use the page’s sign-in button to continue.') if ok
                                    else self.tr('The login fields changed or already contain text.'))

        self._run_form_script(payload, ready)

    def configure(self):
        if not self._on_target():
            self.notice.setText(self.tr('Open the login page on the configured site first.'))
            return
        self.timer.stop()
        generation = self._generation
        url = bytes(self.browser.url().toEncoded()).decode('ascii')

        def discovered(pairs):
            if not self._on_target() or generation != self._generation:
                return
            if not pairs:
                self.notice.setText(self.tr('No supported login fields found. Open the username and password form first.'))
                return
            credential = self._saved_credential()
            dialog = LoginSetup(pairs, credential, self)
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            if isdeleted(dialog):
                return
            login = dialog.fields.currentData() if accepted else None
            values = dialog.editor.values() if accepted and dialog.editor is not None else None
            if dialog.editor is not None:
                dialog.editor.password.clear()
            if values is not None:
                values.pop('key_passphrase')
            dialog.deleteLater()
            if not accepted or not self._on_target() or generation != self._generation:
                return
            self._save_login(login, values)

        self._run_form_script({'url': url}, discovered)

    def _save_login(self, login, values, *, fill=True):
        try:
            records = self.vault.profiles(self.profile_id)
            if not records or records[0].get('web_options') != self.web_options:
                raise ValueError('The connection changed. Reopen it before configuring sign-in.')
            profile = records[0]
            options = dict(self.web_options, login=login)
            profile['web_options'] = options
            if values is not None:
                profile.update(values, credential_source='local')
                profile['ssh_modes'] = dict(profile.get('ssh_modes', {}), username='override')
            self.vault.save(profile)
        except ValueError as error:
            self.notice.setText(self.tr(str(error)))
            return
        except Exception:
            self.notice.setText(self.tr('Unable to save Web sign-in to the encrypted database.'))
            return
        self.web_options = options
        self._stop_watching_login()
        self._filled = not fill
        if not fill:
            self.notice.setText(self.tr('Web sign-in saved to the vault.'))
        self._start_fill()
