from http import HTTPStatus


class StripNotModifiedContentLengthMiddleware:
    """Remove Content-Length from 304 responses.

    CommonMiddleware sets Content-Length: 0 on every non-streaming response,
    but a 304 that sends one must send the length the 200 would have had
    (RFC 9110, section 8.6), so it is safer to send none. Listed before
    CommonMiddleware so it sees the response after CommonMiddleware.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code == HTTPStatus.NOT_MODIFIED:
            del response["Content-Length"]
        return response
