import base64
import json
import threading
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import setup_host as sh
from pull_sources import managed_options


def request():
    return dict(ip='192.0.2.3', port=22, username='tester', password='sample_TEST_only',
                fingerprint='SHA256:'+'x'*43, host='test-host', root='/srv/dojo')


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.hosts=SimpleNamespace(pulls=SimpleNamespace(sources={},lock=threading.RLock()),add=Mock())
        self.manager=sh.SetupManager(self.hosts)

    def finish(self):
        for _ in range(100):
            result=self.manager.latest()
            if result['status']!='running':
                return result
            time.sleep(.01)
        self.fail('worker timeout')

    def test_validate(self):
        self.assertNotIn('password',sh.params(request()))
        for field,value in [('ip','127.0.0.1;ls'),('port',True),('username','-F'),('root','/tmp/../x'),
                            ('host','--x'),('root','/tmp/$(cmd)'),('password',''),('fingerprint','')]:
            with self.subTest(field=field),self.assertRaises(ValueError):
                sh.params(dict(request(),**{field:value}))

    def test_pin_changed(self):
        ssh=Mock()
        @contextmanager
        def connection(*args):
            yield ssh,None,'SHA256:'+'z'*43
        with patch.object(sh,'template',return_value=('b','r')),patch.object(sh,'connect',connection):
            self.manager.start(request())
            job=self.finish()
        self.assertEqual(job['status'],'error')
        self.assertIn('指纹',job['message'])
        ssh.auth_password.assert_not_called()
        self.hosts.add.assert_not_called()

    def test_no_secret_on_error(self):
        with patch.object(sh,'deploy',side_effect=RuntimeError(request()['password'])):
            self.manager.start(request())
            job=self.finish()
        self.assertEqual(job['status'],'error')
        self.assertNotIn(request()['password'],json.dumps(self.manager.jobs))
        self.hosts.add.assert_not_called()

    def test_single_flight_and_commit(self):
        release=threading.Event()
        def worker(info,secret,report):
            self.assertEqual(secret.pop(),request()['password'])
            self.assertNotIn('password',info)
            report('验证','测试')
            release.wait(2)
            return dict(id=info['host'])
        with patch.object(sh,'deploy',worker):
            self.manager.start(request())
            with self.assertRaises(ValueError):
                self.manager.start(request())
            release.set()
            self.assertEqual(self.finish()['status'],'success')
            self.hosts.add.assert_called_once_with({'id':'test-host'})
        self.assertNotIn(request()['password'],json.dumps(self.manager.jobs))

    def test_known_host_untouched(self):
        self.hosts.pulls.sources['test-host']={}
        with self.assertRaises(ValueError):
            self.manager.start(request())
        self.assertEqual(self.manager.latest(),{})
        self.assertEqual(managed_options('normal-alias'),[])
