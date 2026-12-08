import pytest

from remote_manager.storage.vault import Vault


def test_web_login_uses_the_shared_encrypted_credential(tmp_path):
    path = tmp_path / 'connections.db'
    vault = Vault(path, 'master')
    credential_id = vault.save_credential('Firewall admin', 'operator', 'web-test-password')
    url = 'https://firewall.example:8443/login'
    login = dict(url=url, action='https://firewall.example:8443/session',
                 username=['id', 'login-name', 'text'], password=['name', 'login-password', 'password'])
    profile_id = vault.save(dict(name='Firewall', host='firewall.example', port=8443, username='',
                                 identity_file='', protocol='web', credential_source='shared',
                                 credential_id=credential_id, web_options={'url': url, 'login': login}))
    vault.close()

    data = path.read_bytes()
    assert url.encode() not in data and b'web-test-password' not in data
    vault = Vault(path, 'master')
    profile = vault.profiles(profile_id)[0]
    assert profile['web_options']['login'] == login
    assert profile['credential_id'] == credential_id
    assert vault.effective_profile(profile)['password'] == 'web-test-password'

    for destination in ('http://firewall.example:8443/login', 'https://firewall.example/login',
                        'https://other.example:8443/login'):
        for key in ('url', 'action'):
            changed = dict(profile, web_options={'url': url, 'login': dict(login, **{key: destination})})
            with pytest.raises(ValueError):
                vault.save(changed)
    assert vault.profiles(profile_id)[0]['web_options']['login'] == login
    vault.close()


def test_http_autofill_requires_connection_opt_in(qtbot, tmp_path):
    from remote_manager.ui.dialogs import ProfileDialog

    vault = Vault(tmp_path / 'http.db', 'master')
    editor = ProfileDialog(save_callback=vault.save)
    qtbot.addWidget(editor)
    editor.fields['name'].setText('Legacy firewall')
    editor.protocol.setCurrentIndex(editor.protocol.findData('web'))
    url = 'http://firewall.example:8080/login'
    editor.web_url.setText(url)
    assert not editor.web_allow_http.isChecked()
    editor.web_allow_http.setChecked(True)
    editor.save()
    assert editor.result()
    saved = vault.profiles()[0]
    assert saved['web_options'] == {'url': url, 'allow_http_autofill': True}
    login = dict(url=url, action='http://firewall.example:8080/session',
                 username=['id', 'login-name', 'text'], password=['name', 'login-password', 'password'])
    saved['web_options']['login'] = login
    vault.save(dict(saved, username='operator', password='http-test-secret'))
    assert vault.profiles()[0]['web_options']['login'] == login
    with pytest.raises(ValueError):
        vault.save(dict(saved, web_options={'url': url, 'login': login}))
    with pytest.raises(ValueError):
        vault.save(dict(saved, web_options=dict(saved['web_options'], login=dict(
            login, action='http://other.example:8080/session'))))

    edit = ProfileDialog(vault.profiles()[0], save_callback=vault.save)
    qtbot.addWidget(edit)
    assert edit.web_allow_http.isChecked()
    edit.web_allow_http.setChecked(False)
    edit.save()
    assert edit.result()
    assert vault.profiles()[0]['web_options'] == {'url': url}
    assert vault.profiles()[0]['password'] == 'http-test-secret'
    vault.close()
