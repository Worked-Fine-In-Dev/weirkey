export interface Config {
  weirkey: {
    /** Weirkey's root URL, for example `https://weirkey.example.com`. */
    baseUrl: string;
    /**
     * The Ed25519 private key, in PEM, that the plugin signs its calls to Weirkey with. Weirkey
     * gets the matching public key in `WEIRKEY_BACKSTAGE_PUBLIC_KEY`.
     * @visibility secret
     */
    privateKey: string;
  };
}
