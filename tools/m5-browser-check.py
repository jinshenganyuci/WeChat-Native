"""Debian lab / Chromium. Reads an ephemeral browser code only from stdin."""
import argparse
import ipaddress
import json
import os
import pathlib
import re
import sys
import time

parser = argparse.ArgumentParser(epilog='Set HERMES_PHONE_IP to the phone IPv4 address.')
parser.add_argument('output',type=pathlib.Path)
parser.add_argument('pin')
parser.add_argument('--send-filehelper',action='store_true')
args=parser.parse_args()
contact_query = os.environ.get('HERMES_TEST_CONTACT', '').strip()
if not contact_query:
    parser.error('set HERMES_TEST_CONTACT to a unique test contact for the read-only search')
try:
    phone_ip=ipaddress.IPv4Address(os.environ.get('HERMES_PHONE_IP', ''))
except ValueError:
    parser.error('set HERMES_PHONE_IP to the phone IPv4 address')
ROOT=f'https://{phone_ip}:38444/'
assert re.fullmatch(r'[A-Za-z0-9+/]{43}=', args.pin)
from playwright.sync_api import sync_playwright

code=sys.stdin.read().strip()
assert re.fullmatch(r'[0-9a-f]{32}',code)
folder=args.output
folder.mkdir(mode=0o700,exist_ok=False)
errors=[]
metrics={}

def check(view):
    page.evaluate('document.fonts.ready.then(()=>true)')
    page.wait_for_timeout(300)
    dims=page.evaluate('''() => [innerWidth,document.documentElement.scrollWidth,innerHeight, document.documentElement.scrollHeight]''')
    metrics[view]=dims
    assert dims[0]==dims[1],(view,dims)
    page.screenshot(path=str(folder/('m5-'+view+'.png')),animations="disabled",full_page=page.viewport_size["width"]>600)

def nav(view):
    page.locator('[data-nav='+view+']').click()
    page.locator('#view-'+view).wait_for()

def watch(resp):
    if resp.status>=400 and not (resp.url==ROOT+'api/session' and resp.status==401):
        print('failed request',resp.status,resp.url.split('?')[0].split('/')[3:5],flush=True)

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path='/usr/bin/chromium',args=['--ignore-certificate-errors-spki-list='+args.pin,'--disable-background-networking'])
    ctx=browser.new_context(service_workers='block',locale='zh-CN',timezone_id='Asia/Shanghai',
        viewport={'width':1440,'height':960},color_scheme='light')
    page=ctx.new_page()
    page.on('pageerror',lambda e: errors.append(type(e).__name__))
    page.on('response',watch)
    page.set_default_timeout(8000)
    page.goto(ROOT)
    if page.url != ROOT:
        raise SystemExit('Phone console redirected before login.')
    page.locator('#login-form').wait_for()
    page.locator('#pair-code').fill(code)
    del code
    with page.expect_response(ROOT+'api/login') as resp:
        page.locator('#login-submit').click()
    assert resp.value.status==200, resp.value.status
    page.locator('#stats button').first.wait_for()
    t=time.monotonic()
    page.reload()
    page.locator('#stats button').first.wait_for()
    metrics['refresh_ms']=round((time.monotonic()-t)*1000)
    print('signed in',page.locator('#headline').inner_text(),flush=True)
    page.locator('#diagnose').click()
    page.locator('#dialog-actions button').first.wait_for()
    page.locator('#close').click()
    if args.send_filehelper:
        page.locator('#test-send').click()
        with page.expect_response(ROOT+'api/test') as posted:
            page.locator('#confirm-test').click()
        assert posted.value.status==200
        task=posted.value.json()
        assert task['kind']=='text'
        for _ in range(15):
            time.sleep(1)
            task=page.evaluate("async id=>(await fetch('/api/tasks/'+id)).json()",task['id'])
            if task['state'] not in ('queued','preparing','submitting'):break
        metrics['filehelper']=task['state']
        print('filehelper',task['state'],flush=True)
        assert task['state']=='sent'
        nav('overview')
        page.reload()
        page.locator('#stats button').first.wait_for()
    for name,width,height in [('desktop',1440,960),('mobile',390,844)]:
        page.set_viewport_size({'width':width,'height':height})
        nav('overview')
        check(name)
        nav('tasks')
        page.locator('[data-filter=all]').click()
        page.locator('#task-list button').first.wait_for()
        check(name+'-tasks')
        page.locator('[data-filter=unknown]').click()
        page.locator('#task-list button').first.wait_for()
        page.locator('#task-list button').first.click()
        page.locator('#task-detail').wait_for()
        assert page.locator('#task-detail').inner_text().strip()
        nav('contacts')
        page.locator('#search').fill(contact_query)
        with page.expect_response(ROOT+'api/contacts') as res:
            page.locator('#search-submit').click()
        assert res.value.ok
        items=res.value.json()['items']
        assert len(items)==1, len(items)
        nav('settings')
        page.locator('#allow-test:enabled').wait_for(state='attached')
        check(name+'-settings')
        if name=='desktop':
            with page.expect_download() as down:
                page.locator('#export').click()
            diag=down.value.path().read_text()
            assert 'wxid_' not in diag and contact_query not in diag and 'csrf' not in diag
            metrics['export_ok']=True
        if name=='mobile':
            page.locator('#theme').click()
            nav('overview')
            check(name+'-dark')
    ctx.set_offline(True)
    page.locator('#refresh').click()
    page.locator('#offline').wait_for()
    ctx.set_offline(False)
    # Chromium may fire the 'online' refresh before a retry button can be clicked.
    # Verify recovery either way without clicking a button which is already gone.
    page.locator('#offline').wait_for(state='hidden', timeout=18000)
    page.locator('#logout').click()
    page.locator('#confirm-logout').click()
    page.locator('#login-form').wait_for()
    assert not any(c['name']=='__Host-wn_console' for c in ctx.cookies())
    metrics['errors']=errors
    assert not errors,errors
    print(json.dumps(metrics))
    (folder/'metrics.json').write_text(json.dumps(metrics,indent=2))
    browser.close()
