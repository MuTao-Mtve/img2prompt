// Apply Windows product metadata and icon to the copied Electron executable.
// Usage: node scripts/patch-exe.mjs <exe> <icon> <productName> <description> <author> <version>
import { rcedit } from 'rcedit';

const [exe, icon, productName, description, author, version] = process.argv.slice(2);
if (!exe || !icon || !productName || !version) {
  console.error('usage: node scripts/patch-exe.mjs <exe> <icon> <productName> <description> <author> <version>');
  process.exit(2);
}
await rcedit(exe, {
  icon,
  'version-string': {
    ProductName: productName,
    FileDescription: description || productName,
    CompanyName: author || 'MuTao',
    LegalCopyright: 'Copyright (c) 2026 ' + (author || 'MuTao'),
    OriginalFilename: productName + '.exe',
    InternalName: 'img2prompt',
    Comments: 'Portable Electron app for img2prompt',
  },
  'file-version': version,
  'product-version': version,
});
console.log('patched exe metadata: ' + exe);
