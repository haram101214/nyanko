import os
from pathlib import Path
import sys
import unittest
import httpx

os.environ['APP_PASSWORD']='TEST-only-password-not-for-deployment'
os.environ['ENABLE_LIVE']='0'
os.environ['COOKIE_SECURE']='1'
os.environ['PRIVATE_DATA_DIR']=str(Path(__file__).resolve().parent.parent/'test-private-data')
sys.path.insert(0,str(Path(__file__).resolve().parent))
import main

class HostedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import shutil
        if main.ACTIVE: shutil.rmtree(main.ACTIVE['folder'],ignore_errors=True)
        main.ACTIVE=None; main.ATTEMPTS.clear()
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='https://testserver',headers={'Origin':'https://testserver'})
        self.csrf=''
    async def asyncTearDown(self):
        await self.client.aclose()
        import shutil
        if main.ACTIVE: shutil.rmtree(main.ACTIVE['folder'],ignore_errors=True)
        main.ACTIVE=None

    async def login(self):
        r=await self.client.post('/api/login',json={'password':'TEST-only-password-not-for-deployment'})
        self.assertEqual(r.status_code,200,r.text)
        self.csrf=r.json()['csrf']
        self.client.headers['X-CSRF-Token']=self.csrf
        return r
    async def load(self):
        await self.login()
        r=await self.client.post('/api/load',json={'transfer_code':'demo','confirmation_code':'demo','country':'kr','confirmed':True})
        self.assertTrue(r.json()['ok'],r.text)

    async def test_unauthorized(self):
        self.assertEqual((await self.client.get('/api/status')).status_code,401)
    async def test_index_no_local_exe(self):
        r=await self.client.get('/')
        self.assertEqual(r.status_code,200)
        self.assertIn('hostLoginButton',r.text)
        self.assertNotIn('nyanko-cart://',r.text)
        self.assertNotIn('TEST-only-password-not-for-deployment',r.text)
    async def test_health_demo(self):
        r=await self.client.get('/api/health')
        self.assertEqual(r.json()['mode'],'DEMO')
        self.assertFalse(r.json()['live_verified'])
    async def test_cookie_flags(self):
        r=await self.login()
        c=r.headers['set-cookie'].lower()
        for flag in ['httponly','secure','samesite=strict','path=/api']:
            self.assertIn(flag,c)
    async def test_bad_password(self):
        r=await self.client.post('/api/login',json={'password':'wrong'})
        self.assertEqual(r.status_code,401)
    async def test_bad_origin(self):
        r=await self.client.post('/api/login',json={'password':'TEST-only-password-not-for-deployment'},headers={'Origin':'https://evil.example'})
        self.assertEqual(r.status_code,403)
    async def test_missing_csrf(self):
        await self.login()
        del self.client.headers['X-CSRF-Token']
        self.assertEqual((await self.client.post('/api/load',json={})).status_code,403)
    async def test_wrong_csrf(self):
        await self.login()
        r=await self.client.post('/api/load',json={},headers={'X-CSRF-Token':'wrong'})
        self.assertEqual(r.status_code,403)
    async def test_load_confirm_required(self):
        await self.login()
        self.assertEqual((await self.client.post('/api/load',json={'confirmed':False})).status_code,400)
    async def test_demo_load(self):
        await self.load()
        r=await self.client.get('/api/status')
        self.assertEqual(set(r.json()['state']['supported_ids']),{22,6,7})
    async def test_preview_does_not_upload(self):
        await self.load()
        r=await self.client.post('/api/preview',json={'rows':[{'id':22,'add_quantity':5000}]})
        self.assertTrue(r.json()['ok'])
        self.assertIsNone(main.ACTIVE['api']._backend.receipt)
    async def test_commit_and_replay(self):
        await self.load()
        p=(await self.client.post('/api/preview',json={'rows':[{'id':22,'add_quantity':5000}]})).json()
        data={'token':p['token'],'confirmed':True,'warnings_accepted':True}
        r=await self.client.post('/api/commit',json=data)
        self.assertTrue(r.json()['ok'],r.text)
        self.assertIn('DEMO',r.json()['transfer_code'])
        self.assertEqual((await self.client.post('/api/commit',json=data)).status_code,409)
    async def test_commit_needs_consent(self):
        await self.load()
        p=(await self.client.post('/api/preview',json={'rows':[{'id':22,'add_quantity':1}]})).json()
        self.assertEqual((await self.client.post('/api/commit',json={'token':p['token'],'confirmed':False})).status_code,400)
    async def test_unknown_no_silent_success(self):
        await self.load()
        r=await self.client.post('/api/preview',json={'rows':[{'id':999,'add_quantity':1}]})
        self.assertFalse(r.json()['ok'])
        self.assertIsNone(main.ACTIVE['preview'])
    async def test_duplicate_bad_qty(self):
        await self.load()
        for rows in [[{'id':22,'add_quantity':True}],[{'id':22,'add_quantity':-1}],[{'id':22,'add_quantity':1},{'id':22,'add_quantity':2}]]:
            r=await self.client.post('/api/preview',json={'rows':rows})
            self.assertFalse(r.json()['ok'])
    async def test_logout_deletes(self):
        await self.load()
        folder=main.ACTIVE['folder']; (folder/'dummy').write_text('test')
        self.assertEqual((await self.client.post('/api/logout',json={})).status_code,200)
        self.assertFalse(folder.exists())
        self.assertEqual((await self.client.get('/api/status')).status_code,401)
    async def test_no_public_files(self):
        for p in ['/backend/main.py','/private-data/a','/.env','/docs','/api/backup']:
            r=await self.client.get(p)
            self.assertIn(r.status_code,[404,405])
    async def test_oversize(self):
        r=await self.client.post('/api/login',content='x'*20000)
        self.assertEqual(r.status_code,413)
    async def test_second_login_blocked(self):
        await self.login()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url='https://testserver',headers={'Origin':'https://testserver'}) as second:
            r=await second.post('/api/login',json={'password':'TEST-only-password-not-for-deployment'})
            self.assertEqual(r.status_code,409)
    async def test_receipt_recovery(self):
        await self.load()
        p=(await self.client.post('/api/preview',json={'rows':[{'id':22,'add_quantity':1}]})).json()
        await self.client.post('/api/commit',json={'token':p['token'],'confirmed':True,'warnings_accepted':True})
        r=await self.client.post('/api/receipt',json={})
        self.assertTrue(r.json()['ok'])

if __name__=='__main__':
    unittest.main()
