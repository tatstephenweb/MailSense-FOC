// PUSH NOTIFICATIONS
self.addEventListener('push', function(event) {
    const data = event.data.json();

    event.waitUntil(
        self.registration.showNotification(data.title, {
            body: data.body,
            icon: '/static/icon.png'   // use your existing MailSense icon
        })
    );
});


