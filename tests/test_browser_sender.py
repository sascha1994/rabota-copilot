import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, Mock, MagicMock, patch
from threading import get_ident

from app.browser_sender import (
    ADD_LETTER_BUTTON,
    BrowserSender,
    BrowserVerificationRequired,
    FOREIGN_CONTINUE,
    FOREIGN_WARNING,
    LETTER_INPUT,
    RESPONSE_LINK,
    RESUME_TRIGGER,
    SCREENING_QUESTIONS,
    SUCCESS_TEXT,
    SeriesBrowserSender,
    SubmissionBlocked,
)


class BrowserSenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.sender = BrowserSender({'BROWSER_PROFILE_DIR':self.temp.name,
            'RABOTA_RESUME_GRAPHIC':'a'*35})
        self.package = {'job_id':1,'revision':1,'vacancy_id':'123','metadata_json':json.dumps({'direction':'graphic'}),
                        'resume_text':'Резюме','letter_text':'Письмо'}

    def tearDown(self):
        self.temp.cleanup()

    def context(self):
        page = Mock()
        warning = Mock()
        warning.filter.return_value = warning
        warning.is_visible.return_value = False
        page.get_by_text.side_effect = lambda pattern,**kwargs: warning if pattern is FOREIGN_WARNING else page.get_by_text.return_value
        field = Mock()
        field.input_value.return_value = 'Письмо'
        submit = Mock()
        submit.is_visible.return_value = True
        field.locator.return_value.get_by_role.return_value.all.return_value = [submit]
        page.locator.return_value.all.return_value = [submit]
        page.locator.return_value.inner_text.return_value = ''
        context = Mock(pages=[page])
        manager = MagicMock()
        manager.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        return manager,page,field,submit

    def test_no_site_resume_mapping_fails_before_browser(self):
        self.package['metadata_json'] = json.dumps({'direction':'web_ui'})
        with self.assertRaises(SubmissionBlocked):
            self.sender.validate(self.package)

    def test_web_and_ux_are_distinct_and_legacy_ai_cannot_select_narrative(self):
        sender = BrowserSender({'BROWSER_PROFILE_DIR': self.temp.name,
            'RABOTA_RESUME_WEB': 'a'*35, 'RABOTA_RESUME_WEB_UI': 'b'*35,
            'RABOTA_RESUME_GRAPHIC': 'c'*35, 'RABOTA_RESUME_NARRATIVE': 'd'*35,
            'RABOTA_RESUME_AI': 'd'*35})
        for direction, expected in [('web','a'),('web_ui','b'),('graphic','c'),('narrative','d')]:
            package = dict(self.package,metadata_json=json.dumps({'direction':direction}))
            self.assertEqual(sender.validate(package),expected*35)
        with self.assertRaises(SubmissionBlocked):
            sender.validate(dict(self.package,metadata_json=json.dumps({'direction':'ai'})))

    def test_send_uses_existing_resume_and_fills_only_the_letter(self):
        manager,page,field,submit = self.context()
        with patch('playwright.sync_api.sync_playwright',return_value=manager), \
             patch.object(self.sender,'guard'), \
             patch.object(self.sender,'_open_response',return_value=field) as open_response:
            receipt = self.sender.send(self.package)
        self.assertEqual(receipt['resume_id'],'a'*35)
        self.assertEqual(receipt['vacancy_id'],'123')
        page.goto.assert_called_once_with('https://rabota.by/vacancy/123',wait_until='domcontentloaded')
        self.assertEqual(open_response.call_args.args,(page,'a'*35))
        field.fill.assert_called_once_with('Письмо')
        launch = manager.__enter__.return_value.chromium.launch_persistent_context
        self.assertTrue(launch.call_args.kwargs['chromium_sandbox'])
        self.assertEqual(len(receipt['letter_hash']),64)
        self.assertNotIn('resume_hash',receipt)
        self.assertEqual(submit.click.call_args_list, [call(trial=True), call()])

    def test_error_after_click_is_ambiguous(self):
        manager,page,field,submit = self.context()
        page.get_by_text.return_value.filter.return_value.first.wait_for.side_effect = TimeoutError()
        with patch('playwright.sync_api.sync_playwright',return_value=manager), \
             patch.object(self.sender,'guard'), \
             patch.object(self.sender,'_open_response',return_value=field):
            with self.assertRaisesRegex(RuntimeError, 'ожидание подтверждения.*TimeoutError'):
                self.sender.send(self.package)
        self.assertEqual(submit.click.call_args_list, [call(trial=True), call()])

    def test_obstructed_submit_stops_before_dispatch(self):
        manager, page, field, submit = self.context()
        submit.click.side_effect = TimeoutError()
        with patch('playwright.sync_api.sync_playwright', return_value=manager), \
             patch.object(self.sender, 'guard'), \
             patch.object(self.sender, '_open_response', return_value=field):
            with self.assertRaisesRegex(SubmissionBlocked, 'до нажатия.*доступности кнопки'):
                self.sender.send(self.package)
        submit.click.assert_called_once_with(trial=True)

    def test_pause_guard_prevents_final_click(self):
        manager,page,field,submit = self.context()
        self.package['_before_submit'] = Mock(side_effect=SubmissionBlocked('Пауза'))
        with patch('playwright.sync_api.sync_playwright',return_value=manager), \
             patch.object(self.sender,'guard'), \
             patch.object(self.sender,'_open_response',return_value=field):
            with self.assertRaises(SubmissionBlocked):
                self.sender.send(self.package)
        submit.click.assert_called_once_with(trial=True)

    def test_guard_rejects_login_redirect_and_new_consent(self):
        page = Mock(url='https://account.hh.ru/login')
        with self.assertRaises(SubmissionBlocked):
            self.sender.guard(page)
        page.url = 'https://rabota.by/vacancy/123'
        page.locator.return_value.inner_text.return_value = 'Даю согласие на передачу персональных данных'
        with self.assertRaises(SubmissionBlocked):
            self.sender.guard(page)

    def test_guard_rejects_logged_out_page_with_login_button(self):
        page = Mock(url='https://rabota.by/vacancy/140128730')
        body = Mock()
        body.inner_text.return_value = ''
        login_btn = Mock()
        login_btn.count.return_value = 1
        login_btn.first.is_visible.return_value = True
        page.locator.side_effect = lambda selector: login_btn if selector == '[data-qa~="login"]' else body
        page.get_by_role.return_value.is_visible.return_value = False
        with self.assertRaisesRegex(SubmissionBlocked, 'не авторизована'):
            self.sender.guard(page)

    def test_site_confirmation_handles_nonbreaking_spaces(self):
        for text in ('Вы\u00a0откликнулись', 'Вы\u202fоткликнулись', 'Резюме доставлено', 'Отклик отправлен'):
            self.assertIsNotNone(SUCCESS_TEXT.search(text))
        self.assertIsNone(SUCCESS_TEXT.search('Откликнуться'))

    def warning_page(self):
        page = Mock()
        title,button = Mock(),Mock()
        title.all.return_value = [title]
        button.all.return_value = [button]
        page.get_by_text.return_value = title
        page.get_by_role.return_value = button
        return page,title,button

    def test_foreign_warning_checks_package_before_continuing(self):
        page,title,button = self.warning_page()
        before = Mock()
        with patch.object(self.sender,'guard'):
            self.sender._continue_foreign_warning(page,before)
        before.assert_called_once()
        self.assertEqual(button.click.call_args_list, [call(trial=True), call()])
        title.wait_for.assert_called_once_with(state='hidden',timeout=15000)
        for label in ('Все равно откликнуться','Всё равно откликнуться'):
            self.assertIsNotNone(FOREIGN_CONTINUE.fullmatch(label))

    def test_foreign_warning_check_mode_does_not_continue(self):
        page,title,button = self.warning_page()
        with patch.object(self.sender,'guard'),self.assertRaises(SubmissionBlocked):
            self.sender._continue_foreign_warning(page,None)
        button.click.assert_not_called()

    def test_foreign_warning_respects_pause(self):
        page,title,button = self.warning_page()
        with patch.object(self.sender,'guard'),self.assertRaises(SubmissionBlocked):
            self.sender._continue_foreign_warning(page,Mock(side_effect=SubmissionBlocked('Пауза')))
        button.click.assert_called_once_with(trial=True)

    def test_foreign_warning_after_submit_requires_success(self):
        manager,page,field,submit = self.context()
        warning = Mock()
        page.get_by_text.side_effect = lambda pattern,**kwargs: warning if pattern is FOREIGN_WARNING else page.get_by_text.return_value
        with patch('playwright.sync_api.sync_playwright',return_value=manager), \
             patch.object(self.sender,'guard'), \
             patch.object(self.sender,'_open_response',return_value=field), \
             patch.object(self.sender,'_continue_foreign_warning') as proceed:
            receipt = self.sender.send(self.package)
        proceed.assert_called_once()
        self.assertEqual(submit.click.call_args_list, [call(trial=True), call()])
        self.assertEqual(receipt['vacancy_id'],'123')

    def test_foreign_warning_before_form_is_handled(self):
        page = Mock()
        page.locator.return_value.inner_text.return_value = ''
        title,warning,consent = Mock(),Mock(),Mock()
        warning.is_visible.side_effect = [True,False]
        consent.is_visible.return_value = False
        response_link = Mock()
        actions = Mock()
        actions.all.return_value = [response_link]
        response_button = Mock()
        response_button.or_.return_value = actions
        page.get_by_role.side_effect = lambda role,**kwargs: response_button if kwargs.get('name')=='Откликнуться' else consent
        page.get_by_text.side_effect = lambda pattern,**kw: warning if pattern is FOREIGN_WARNING else title
        selected = Mock()
        before = Mock()
        with patch.object(self.sender,'guard'),patch.object(self.sender,'_only_visible',return_value=selected), \
             patch.object(self.sender,'_continue_foreign_warning') as proceed:
            field = self.sender._open_response(page,'a'*35,before_warning=before)
        proceed.assert_called_once_with(page,before)
        response_link.click.assert_called_once()
        page.locator.assert_any_call(RESPONSE_LINK)
        self.assertEqual(field,page.locator.return_value)

    def test_magritte_bottom_sheet_selects_resume_by_id_and_handles_optional_or_mandatory_letter(self):
        resume_id = 'a' * 35
        for letter_initially_visible in (False, True):
            with self.subTest(letter_initially_visible=letter_initially_visible):
                page = Mock()
                title, warning, consent = Mock(), Mock(), Mock()
                warning.is_visible.return_value = False
                consent.is_visible.return_value = False
                apply_link = Mock()
                apply_link.is_visible.return_value = True
                apply_link.is_enabled.return_value = True
                apply_btn = Mock()
                apply_btn.or_.return_value.all.return_value = [apply_link]

                trigger = Mock()
                trigger.is_visible.return_value = True
                trigger_loc = Mock()
                trigger_loc.count.return_value = 1
                trigger_loc.all.return_value = [trigger]

                radio_label = Mock()
                radio_loc = Mock()
                radio_loc.first.locator.return_value = radio_label

                field = Mock()
                field.is_visible.return_value = letter_initially_visible
                add_btn = Mock()
                add_btn.or_.return_value = add_btn
                add_btn.first.is_visible.return_value = not letter_initially_visible

                body = Mock()
                body.inner_text.return_value = ''

                def locator_for(selector):
                    if selector == 'body':
                        return body
                    if selector == RESUME_TRIGGER:
                        return trigger_loc
                    if f'id="resume_{resume_id}"' in selector:
                        return radio_loc
                    if selector == LETTER_INPUT:
                        return field
                    if selector == ADD_LETTER_BUTTON:
                        return add_btn
                    return Mock()

                page.locator.side_effect = locator_for
                page.get_by_role.side_effect = lambda role, **kw: apply_btn if kw.get('name') == 'Откликнуться' else consent
                page.get_by_text.side_effect = lambda pattern, **kw: warning if pattern is FOREIGN_WARNING else title

                with patch.object(self.sender, 'guard'):
                    returned = self.sender._open_response(page, resume_id)

                self.assertIs(returned, field)
                trigger.click.assert_called_once()
                radio_loc.first.wait_for.assert_called_once_with(state='attached', timeout=10000)
                radio_label.click.assert_called_once()
                if letter_initially_visible:
                    add_btn.first.click.assert_not_called()
                else:
                    add_btn.first.click.assert_called_once()
                field.wait_for.assert_called_once_with(state='visible', timeout=10000)

    def test_prefers_primary_response_link_over_toast_button(self):
        resume_id = 'a' * 35
        page = Mock()
        title, warning, consent = Mock(), Mock(), Mock()
        warning.is_visible.return_value = False
        consent.is_visible.return_value = False
        questions = Mock()
        questions.count.return_value = 0

        primary_link = Mock()
        primary_link.is_visible.return_value = True
        primary_link.is_enabled.return_value = True
        links_loc = Mock()
        links_loc.filter.return_value.all.return_value = [primary_link]

        toast_button = Mock()
        toast_button.is_visible.return_value = True
        toast_button.is_enabled.return_value = True
        buttons_loc = Mock()
        buttons_loc.or_.return_value.all.return_value = [toast_button, primary_link]

        trigger = Mock()
        trigger.is_visible.return_value = True
        trigger_loc = Mock()
        trigger_loc.count.return_value = 1
        trigger_loc.all.return_value = [trigger]

        radio_loc = Mock()
        field = Mock()
        field.is_visible.return_value = True
        add_btn = Mock()
        add_btn.or_.return_value = add_btn

        body = Mock()
        body.inner_text.return_value = ''

        def locator_for(selector):
            if selector == 'body':
                return body
            if selector == RESPONSE_LINK:
                return links_loc
            if selector == RESUME_TRIGGER:
                return trigger_loc
            if f'id="resume_{resume_id}"' in selector:
                return radio_loc
            if selector == LETTER_INPUT:
                return field
            if selector == ADD_LETTER_BUTTON:
                return add_btn
            return Mock()

        page.locator.side_effect = locator_for
        page.get_by_role.side_effect = lambda role, **kw: buttons_loc if kw.get('name') == 'Откликнуться' else consent
        page.get_by_text.side_effect = (
            lambda pattern, **kw: warning if pattern is FOREIGN_WARNING
            else (questions if pattern is SCREENING_QUESTIONS else title)
        )

        with patch.object(self.sender, 'guard'):
            self.sender._open_response(page, resume_id)

        primary_link.click.assert_called_once()
        toast_button.click.assert_not_called()

    def test_screening_questions_vacancy_blocks_before_submit(self):
        page = Mock()
        title, warning, consent = Mock(), Mock(), Mock()
        warning.is_visible.return_value = False
        consent.is_visible.return_value = False
        questions = Mock()
        questions.count.return_value = 1
        questions.first.is_visible.return_value = True

        primary_link = Mock()
        primary_link.is_visible.return_value = True
        primary_link.is_enabled.return_value = True
        links_loc = Mock()
        links_loc.filter.return_value.all.return_value = [primary_link]

        body = Mock()
        body.inner_text.return_value = ''
        page.locator.side_effect = lambda selector: (
            body if selector == 'body' else (links_loc if selector == RESPONSE_LINK else Mock())
        )
        page.get_by_role.side_effect = lambda role, **kw: consent
        page.get_by_text.side_effect = (
            lambda pattern, **kw: warning if pattern is FOREIGN_WARNING
            else (questions if pattern is SCREENING_QUESTIONS else title)
        )

        with patch.object(self.sender, 'guard'):
            with self.assertRaisesRegex(SubmissionBlocked, 'вопросы работодателя'):
                self.sender._open_response(page, 'a' * 35)

    def test_failure_logs_detailed_diagnostics_to_console(self):
        import io
        manager, page, field, submit = self.context()
        page.url = 'https://rabota.by/vacancy/140157248'
        page.title.return_value = 'Вакансия UI/UX'
        page.is_closed.return_value = False
        page.locator.return_value.count.return_value = 0
        with patch('playwright.sync_api.sync_playwright', return_value=manager), \
             patch.object(self.sender, 'guard'), \
             patch.object(self.sender, '_open_response', side_effect=TimeoutError('Locator.wait_for: Timeout 8000ms exceeded')), \
             patch('sys.stdout', new_callable=io.StringIO) as out, \
             patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaisesRegex(SubmissionBlocked, 'открытие формы отклика'):
                self.sender.send(self.package)
        self.assertIn('start send job=1 rev=1 vacancy=123', out.getvalue())
        self.assertIn('Timeout 8000ms exceeded', err.getvalue())
        self.assertIn('https://rabota.by/vacancy/140157248', err.getvalue())

    def test_browser_check_waits_for_the_site_to_finish_and_never_solves_captcha(self):
        page = Mock()
        text = page.locator.return_value.inner_text
        text.side_effect = ['Проверка вашего браузера', 'Вакансия открыта']
        with patch('app.browser_sender.time.sleep'):
            self.sender._browser_verification(page)
        self.assertEqual(text.call_count,2)
        text.side_effect = None
        for message in ('Подтвердите, что вы не робот',
                        'Проверка браузера перед переходом на rabota.by\n'
                        'Не удалось проверить ваш браузер автоматически. Чтобы продолжить, пройдите ручную проверку',
                        'Проверка браузера\nЯ не робот\nDDOS-GUARD'):
            text.return_value = message
            with self.subTest(message=message), patch('app.browser_sender.time.sleep') as wait:
                with self.assertRaises(BrowserVerificationRequired):
                    self.sender._browser_verification(page)
                wait.assert_not_called()

    def test_cdp_url_validate_allows_missing_local_profile_and_rejects_bad_url(self):
        missing_profile = str(Path(self.temp.name) / 'no-local-profile')
        sender = BrowserSender({
            'BROWSER_PROFILE_DIR': missing_profile,
            'BROWSER_CDP_URL': 'http://shared-browser:9222',
            'RABOTA_RESUME_GRAPHIC': 'a' * 35,
        })
        self.assertEqual(sender.validate(self.package), 'a' * 35)
        for bad_url in ('ftp://shared-browser:9222', 'shared-browser:9222', 'http://'):
            bad_sender = BrowserSender({
                'BROWSER_PROFILE_DIR': missing_profile,
                'BROWSER_CDP_URL': bad_url,
                'RABOTA_RESUME_GRAPHIC': 'a' * 35,
            })
            with self.subTest(bad_url=bad_url), self.assertRaisesRegex(SubmissionBlocked, 'BROWSER_CDP_URL'):
                bad_sender.validate(self.package)

    def test_cdp_mode_connects_over_cdp_opens_and_closes_own_tab(self):
        _, tab, field, submit = self.context()
        tab.is_closed.return_value = False
        existing_page = Mock()
        context = Mock(pages=[existing_page])
        context.new_page.return_value = tab
        browser = Mock(contexts=[context])
        manager = MagicMock()
        manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
        sender = BrowserSender({
            'BROWSER_PROFILE_DIR': str(Path(self.temp.name) / 'no-local-profile'),
            'BROWSER_CDP_URL': 'http://shared-browser:9222',
            'RABOTA_RESUME_GRAPHIC': 'a' * 35,
        })
        with patch('playwright.sync_api.sync_playwright', return_value=manager), \
             patch.object(sender, 'guard'), \
             patch.object(sender, '_open_response', return_value=field):
            receipt = sender.send(self.package)
        self.assertEqual(receipt['vacancy_id'], '123')
        manager.__enter__.return_value.chromium.connect_over_cdp.assert_called_once_with('http://shared-browser:9222')
        manager.__enter__.return_value.chromium.launch_persistent_context.assert_not_called()
        context.new_page.assert_called_once_with()
        existing_page.goto.assert_not_called()
        tab.close.assert_called_once_with()
        context.close.assert_not_called()
        browser.close.assert_called_once_with()
        self.assertEqual(submit.click.call_args_list, [call(trial=True), call()])

    def test_cdp_mode_preserves_tab_on_browser_verification(self):
        _, tab, _, _ = self.context()
        tab.is_closed.return_value = False
        context = Mock(pages=[Mock()])
        context.new_page.return_value = tab
        browser = Mock(contexts=[context])
        manager = MagicMock()
        manager.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
        sender = BrowserSender({
            'BROWSER_PROFILE_DIR': str(Path(self.temp.name) / 'no-local-profile'),
            'BROWSER_CDP_URL': 'http://shared-browser:9222',
            'RABOTA_RESUME_GRAPHIC': 'a' * 35,
        })
        with patch('playwright.sync_api.sync_playwright', return_value=manager), \
             patch.object(sender, 'guard', side_effect=BrowserVerificationRequired):
            with self.assertRaises(BrowserVerificationRequired):
                sender.send(self.package)
        tab.close.assert_not_called()
        browser.close.assert_called_once_with()


class BrowserSeriesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sender = SeriesBrowserSender({'BROWSER_PROFILE_DIR':self.temp.name})
        self.addAsyncCleanup(self.sender.close_series)
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.context = Mock(pages=[self.page])
        self.closed = asyncio.Event()
        self.threads = []
        loop = asyncio.get_running_loop()

        def close():
            self.threads.append(get_ident())
            loop.call_soon_threadsafe(self.closed.set)

        def launch(stack):
            self.threads.append(get_ident())
            stack.callback(close)
            return self.context

        self.sender._launch_browser = Mock(side_effect=launch)

    def visit(self, package):
        with self.sender._browser_context() as context:
            self.threads.append(get_ident())
            return context

    async def test_consecutive_sends_reuse_window_then_idle_timer_closes_it(self):
        with patch.object(self.sender,'send',side_effect=self.visit):
            self.assertIs(await self.sender.send_in_series({},45),self.context)
            self.assertIs(await self.sender.send_in_series({},45),self.context)
        self.sender._launch_browser.assert_called_once()
        self.assertFalse(self.closed.is_set())
        await self.sender.set_idle_minutes(0)
        await asyncio.wait_for(self.closed.wait(),2)
        self.assertEqual(len(set(self.threads)),1)
        self.assertNotEqual(self.threads[0],get_ident())

    async def test_verification_window_stays_open_until_manual_check_passes(self):
        def challenge(package):
            self.visit(package)
            self.sender._preserve_verification_page(self.page)
            raise BrowserVerificationRequired(window_open=True)

        with patch.object(self.sender,'send',side_effect=challenge), self.assertRaises(BrowserVerificationRequired):
            await self.sender.send_in_series({},45)
        await self.sender.set_idle_minutes(0)
        with patch.object(self.sender,'guard',side_effect=[BrowserVerificationRequired(),None]) as guard:
            with self.assertRaises(BrowserVerificationRequired):
                await self.sender.resume_in_series(0)
            self.assertFalse(self.closed.is_set())
            await self.sender.resume_in_series(0)
            self.assertEqual(guard.call_count,2)
        await asyncio.wait_for(self.closed.wait(),2)
        self.sender._launch_browser.assert_called_once()
