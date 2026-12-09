"""Minimal native Cocoa UI for downloading RIDI books from the cloud."""

import threading
from pathlib import Path

from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSApplication,
    NSApplicationActivationPolicyRegular,
    NSAppearance,
    NSAppearanceNameDarkAqua,
    NSBackingStoreBuffered,
    NSBezelStyleRounded,
    NSButton,
    NSColor,
    NSFont,
    NSImage,
    NSLayoutAttributeCenterY,
    NSLayoutAttributeLeading,
    NSLayoutConstraint,
    NSMakeRect,
    NSMenu,
    NSMenuItem,
    NSModalResponseOK,
    NSOpenPanel,
    NSProgressIndicator,
    NSRoundedBezelStyle,
    NSStackView,
    NSStackViewDistributionFill,
    NSStackViewGravityLeading,
    NSTextField,
    NSSwitchButton,
    NSSmallControlSize,
    NSSize,
    NSUserInterfaceLayoutOrientationHorizontal,
    NSUserInterfaceLayoutOrientationVertical,
    NSView,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
    NSPopUpButton,
)
from Foundation import NSObject, NSUserDefaults
from PyObjCTools import AppHelper
from objc import super as objc_super

from .ridi_download import download_and_decrypt
from .device_identity import resolve_device_id, save_device_id


def _label(text: str, size: float = 13):
    label = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 100, 22))
    label.setStringValue_(text)
    label.setEditable_(False)
    label.setSelectable_(False)
    label.setBezeled_(False)
    label.setDrawsBackground_(False)
    label.setFont_(NSFont.systemFontOfSize_(size))
    return label


def _field(placeholder: str):
    field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 200, 32))
    field.setPlaceholderString_(placeholder)
    field.setBezelStyle_(NSRoundedBezelStyle)
    field.setFont_(NSFont.systemFontOfSize_(13))
    field.setBackgroundColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(0.085, 0.09, 0.105, 1.0))
    field.setTextColor_(NSColor.labelColor())
    return field


def _button(title: str, target, action: str):
    button = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 120, 32))
    button.setTitle_(title)
    button.setFont_(NSFont.systemFontOfSize_(13))
    button.setControlSize_(NSSmallControlSize)
    button.setTarget_(target)
    button.setAction_(action)
    return button


def _symbol_button(symbol: str, tooltip: str, target, action: str):
    button = _button("", target, action)
    image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, tooltip)
    button.setImage_(image)
    button.setBordered_(False)
    button.setToolTip_(tooltip)
    button.setAccessibilityLabel_(tooltip)
    return button


def _rounded_panel(background, border, radius=16):
    panel = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 100, 80))
    panel.setWantsLayer_(True)
    layer = panel.layer()
    layer.setBackgroundColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(*background, 1.0).CGColor())
    layer.setBorderColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(*border, 1.0).CGColor())
    layer.setBorderWidth_(0.75)
    layer.setCornerRadius_(radius)
    layer.setMasksToBounds_(True)
    return panel


class CocoaWindow(NSObject):
    def init(self):
        self = objc_super(CocoaWindow, self).init()
        if self is None:
            return None
        self.defaults = NSUserDefaults.standardUserDefaults()
        self.device_id_value = ""
        self.worker = None
        self.stop_event = None
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 780, 160),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable,
            NSBackingStoreBuffered,
            False,
        )
        self.window.setTitle_("Ridi")
        self.window.setMinSize_(NSSize(700, 145))
        self.window.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua))
        self.root = self.window.contentView()
        self.window.setDelegate_(self)
        self._build_controls()
        self.window.center()
        self._restore()
        self.root.layoutSubtreeIfNeeded()
        return self

    def _build_controls(self):
        self.root.setWantsLayer_(True)
        self.root.layer().setBackgroundColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(0.075, 0.080, 0.092, 1.0).CGColor())
        self.footer_panel = _rounded_panel((0.087, 0.092, 0.108), (0.13, 0.14, 0.16), 14)
        self.footer_panel.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.root.addSubview_(self.footer_panel)

        self.footer_stack = NSStackView.alloc().initWithFrame_(NSMakeRect(0, 0, 700, 32))
        self.footer_stack.setOrientation_(NSUserInterfaceLayoutOrientationHorizontal)
        self.footer_stack.setAlignment_(NSLayoutAttributeCenterY)
        self.footer_stack.setDistribution_(NSStackViewDistributionFill)
        self.footer_stack.setSpacing_(8)
        self.footer_stack.setTranslatesAutoresizingMaskIntoConstraints_(False)
        self.footer_panel.addSubview_(self.footer_stack)

        self.account_button = _symbol_button("person.crop.circle", "Account", self, "editAccount:")
        self.output_field = _field("Output folder")
        self.browse_button = _symbol_button("folder", "Choose output folder", self, "chooseOutput:")
        self.image_mode_popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 112, 34), False)
        self.image_mode_popup.addItemWithTitle_("JPEG / PNG")
        self.image_mode_popup.addItemWithTitle_("WebP")
        self.image_mode_popup.setControlSize_(NSSmallControlSize)
        self.image_mode_popup.setTarget_(self)
        self.image_mode_popup.setAction_("imageModeChanged:")

        self.keep_images_checkbox = NSButton.alloc().initWithFrame_(NSMakeRect(0, 0, 96, 28))
        self.keep_images_checkbox.setButtonType_(NSSwitchButton)
        self.keep_images_checkbox.setTitle_("Keep images")
        self.keep_images_checkbox.setFont_(NSFont.systemFontOfSize_(11))
        self.keep_images_checkbox.setTarget_(self)
        self.keep_images_checkbox.setAction_("keepImagesChanged:")

        self.progress = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(0, 0, 50, 5))
        self.progress.setMinValue_(0)
        self.progress.setMaxValue_(100)
        self.progress.setIndeterminate_(False)
        self.start_button = _button("다운로드 + EPUB/PDF", self, "startOrStop:")
        self.start_button.setBezelStyle_(NSBezelStyleRounded)
        self.start_button.setBezelColor_(NSColor.controlAccentColor())

        controls = (self.account_button, self.output_field, self.browse_button, self.image_mode_popup,
                    self.keep_images_checkbox, self.progress, self.start_button)
        for view in controls:
            self.footer_stack.addView_inGravity_(view, NSStackViewGravityLeading)
        for view, width in ((self.account_button, 28), (self.browse_button, 28),
                            (self.image_mode_popup, 106), (self.keep_images_checkbox, 92),
                            (self.progress, 48), (self.start_button, 174)):
            view.widthAnchor().constraintEqualToConstant_(width).setActive_(True)
        for view in (self.account_button, self.browse_button):
            view.heightAnchor().constraintEqualToConstant_(30).setActive_(True)
        for view in (self.output_field, self.image_mode_popup):
            view.heightAnchor().constraintEqualToConstant_(32).setActive_(True)
        self.start_button.heightAnchor().constraintEqualToConstant_(32).setActive_(True)
        self.output_field.widthAnchor().constraintGreaterThanOrEqualToConstant_(100).setActive_(True)
        self.output_field.setContentHuggingPriority_forOrientation_(250, 0)
        self.output_field.setContentCompressionResistancePriority_forOrientation_(250, 0)

        NSLayoutConstraint.activateConstraints_([
            self.footer_panel.leadingAnchor().constraintEqualToAnchor_constant_(self.root.leadingAnchor(), 16),
            self.footer_panel.trailingAnchor().constraintEqualToAnchor_constant_(self.root.trailingAnchor(), -16),
            self.footer_panel.centerYAnchor().constraintEqualToAnchor_(self.root.centerYAnchor()),
            self.footer_panel.heightAnchor().constraintEqualToConstant_(60),
            self.footer_stack.leadingAnchor().constraintEqualToAnchor_constant_(self.footer_panel.leadingAnchor(), 8),
            self.footer_stack.trailingAnchor().constraintEqualToAnchor_constant_(self.footer_panel.trailingAnchor(), -8),
            self.footer_stack.centerYAnchor().constraintEqualToAnchor_(self.footer_panel.centerYAnchor()),
            self.footer_stack.heightAnchor().constraintEqualToConstant_(34),
        ])

    def windowShouldClose_(self, window):
        return self.worker is None or not self.worker.is_alive()

    def editAccount_(self, sender):
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Account")
        alert.addButtonWithTitle_("Save")
        alert.addButtonWithTitle_("Cancel")
        form = NSStackView.alloc().initWithFrame_(NSMakeRect(0, 0, 360, 40))
        form.setOrientation_(NSUserInterfaceLayoutOrientationVertical)
        form.setAlignment_(NSLayoutAttributeLeading)
        form.setDistribution_(NSStackViewDistributionFill)
        field = _field("Device ID")
        field.setStringValue_(self.device_id_value)
        field.widthAnchor().constraintEqualToConstant_(360).setActive_(True)
        field.heightAnchor().constraintEqualToConstant_(32).setActive_(True)
        form.addView_inGravity_(field, NSStackViewGravityLeading)
        alert.setAccessoryView_(form)
        if alert.runModal() == NSAlertFirstButtonReturn:
            try:
                self.device_id_value = save_device_id(field.stringValue())
            except (ValueError, OSError) as exc:
                error = NSAlert.alloc().init()
                error.setMessageText_("Invalid Device ID")
                error.setInformativeText_(str(exc))
                error.addButtonWithTitle_("OK")
                error.runModal()
                return
            self._save()

    def _restore(self):
        self.device_id_value = resolve_device_id(self.defaults.stringForKey_("device_id") or "")
        self.defaults.setObject_forKey_(self.device_id_value, "device_id")
        self.defaults.synchronize()
        self.defaults.removeObjectForKey_("user_idx")
        default_output = str(Path.home() / "Desktop" / "Ridibooks")
        self.output_field.setStringValue_(self.defaults.stringForKey_("output") or default_output)
        self.image_mode_popup.selectItemAtIndex_(1 if self.defaults.boolForKey_("webp_direct") else 0)
        self.keep_images_checkbox.setState_(1 if self.defaults.boolForKey_("keep_images") else 0)

    def imageModeChanged_(self, sender):
        self._save()

    def keepImagesChanged_(self, sender):
        self._save()

    def _save(self):
        self.defaults.setObject_forKey_(self.device_id_value, "device_id")
        self.defaults.setObject_forKey_(self.output_field.stringValue().strip(), "output")
        self.defaults.setBool_forKey_(self.image_mode_popup.indexOfSelectedItem() == 1, "webp_direct")
        self.defaults.setBool_forKey_(self.keep_images_checkbox.state() == 1, "keep_images")

    def chooseOutput_(self, sender):
        panel = NSOpenPanel.openPanel()
        panel.setCanChooseFiles_(False)
        panel.setCanChooseDirectories_(True)
        panel.setAllowsMultipleSelection_(False)
        panel.setPrompt_("Choose")
        if panel.runModal() == NSModalResponseOK:
            urls = panel.URLs()
            if urls:
                self.output_field.setStringValue_(urls[0].path())
                self._save()

    def startOrStop_(self, sender):
        if self.worker is not None and self.worker.is_alive():
            self.stop_event.set()
            self.start_button.setTitle_("중지 중")
            return
        device_id = self.device_id_value.strip()
        output = self.output_field.stringValue().strip()
        if len(device_id) != 36 or not output:
            alert = NSAlert.alloc().init()
            alert.setMessageText_("Check account")
            alert.setInformativeText_("Device ID and output folder are required.")
            alert.addButtonWithTitle_("OK")
            alert.runModal()
            return
        self._save()
        webp_direct = self.image_mode_popup.indexOfSelectedItem() == 1
        keep_images = self.keep_images_checkbox.state() == 1
        self.progress.setDoubleValue_(0)
        self.start_button.setTitle_("중지")
        self._set_controls_enabled(False)
        self.stop_event = threading.Event()

        def prompt(message, choices):
            event, result = threading.Event(), [None]
            AppHelper.callAfter(self._ridi_prompt, message, choices, event, result)
            event.wait()
            return result[0]

        def on_progress(fraction):
            AppHelper.callAfter(self._set_progress_max, fraction * 100)

        def on_conversion(fraction):
            AppHelper.callAfter(self._set_progress_max, 60 + fraction * 40)

        def work():
            try:
                result = download_and_decrypt(
                    [], device_id, Path(output), webp_direct=webp_direct,
                    keep_images=keep_images, stop=self.stop_event,
                    on_progress=on_progress, on_conversion_progress=on_conversion,
                    prompt=prompt,
                )
                AppHelper.callAfter(self._finish_result, *result)
            except Exception as exc:
                AppHelper.callAfter(self._fail_result, str(exc))

        self.worker = threading.Thread(target=work, name="ridi-cloud-download", daemon=True)
        self.worker.start()

    def _ridi_prompt(self, message, choices, event, result):
        alert = NSAlert.alloc().init()
        alert.setMessageText_("RIDI")
        alert.setInformativeText_(message)
        if len(choices) > 2:
            popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 360, 28), False)
            for choice in choices[1:]:
                popup.addItemWithTitle_(choice)
            alert.setAccessoryView_(popup)
            alert.addButtonWithTitle_(choices[0])
            alert.addButtonWithTitle_("선택")
            response = alert.runModal()
            result[0] = popup.indexOfSelectedItem() + 1 if response == NSAlertFirstButtonReturn + 1 else 0
        else:
            for choice in choices:
                alert.addButtonWithTitle_(choice)
            response = alert.runModal()
            result[0] = max(0, min(len(choices) - 1, response - NSAlertFirstButtonReturn))
        event.set()

    def _set_controls_enabled(self, enabled):
        for control in (self.account_button, self.output_field, self.browse_button,
                        self.image_mode_popup, self.keep_images_checkbox):
            control.setEnabled_(enabled)

    def _set_progress_max(self, value):
        self.progress.setDoubleValue_(max(self.progress.doubleValue(), value))

    def _finish_result(self, done, failed):
        if done or failed:
            self.progress.setDoubleValue_(100)
        if failed:
            alert = NSAlert.alloc().init()
            alert.setMessageText_("Finished")
            alert.setInformativeText_(f"Success {done} · Failed {failed}")
            alert.addButtonWithTitle_("OK")
            alert.runModal()
        self._set_idle()

    def _fail_result(self, message):
        alert = NSAlert.alloc().init()
        alert.setMessageText_("Error")
        alert.setInformativeText_(message)
        alert.addButtonWithTitle_("OK")
        alert.runModal()
        self._set_idle()

    def _set_idle(self):
        self.stop_event = None
        self.worker = None
        self.start_button.setTitle_("다운로드 + EPUB/PDF")
        self._set_controls_enabled(True)


def _install_menu(app):
    menu = NSMenu.alloc().init()
    app_item = NSMenuItem.alloc().init()
    menu.addItem_(app_item)
    app_menu = NSMenu.alloc().init()
    quit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("종료", "terminate:", "q")
    app_menu.addItem_(quit_item)
    app_item.setSubmenu_(app_menu)
    app.setMainMenu_(menu)


def run():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
    _install_menu(app)
    controller = CocoaWindow.alloc().init()
    controller.window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    AppHelper.runEventLoop()
