// Account backend for openedx/end-to-end-tests: the suite's own `automatic`
// backend, with the gateway's registration token on the account creation request.
// e2e.py writes this file into the suite's plugins/ directory.
//
// Never write two opening parentheses in a row here: the file is embedded in the
// pipeline definition, where Concourse reads that as the start of a credential.

import type { APIRequestContext } from '@playwright/test';

import { AutomaticLoginBackend, type AccountBackend } from '../src/accounts';
import { registerLearnerAccount } from '../src/api';

const TOKEN_HEADER = 'X-Access-Token';

const automatic = new AutomaticLoginBackend();

export const accountBackend: AccountBackend = {
  name: 'registration-token',
  createIdentity: (context) => automatic.createIdentity(context),
  activate: () => automatic.activate(),

  async register({ config, request, identity }) {
    const token = process.env.REGISTRATION_ACCESS_TOKEN;
    if (!token) {
      throw new Error('REGISTRATION_ACCESS_TOKEN is not set.');
    }

    // Only this call carries the token. Without maxRedirects, Playwright would
    // resend the header to wherever the LMS redirected the request.
    const post: APIRequestContext['post'] = (url, options) =>
      request.post(url, {
        ...options,
        headers: { ...options?.headers, [TOKEN_HEADER]: token },
        maxRedirects: 0,
      });

    try {
      await registerLearnerAccount({ post } as APIRequestContext, config, identity);
    } catch (error) {
      // A request that never completes (a timeout, a reset) fails with a call log
      // that lists the request headers, and the run's output is the build log.
      if (!(error instanceof Error)) {
        throw new Error(String(error).replaceAll(token, '***'));
      }
      error.message = error.message.replaceAll(token, '***');
      error.stack = error.stack?.replaceAll(token, '***');
      throw error;
    }
  },
};
