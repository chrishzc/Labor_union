import { z } from 'zod';

// Avoid even probing dynamic code generation under the admin application's CSP.
z.config({ jitless: true });
